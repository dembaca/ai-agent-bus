"""The console's HTTP surface: the heap the hook API taught (bounded
headers, ordered answers), the routes of ADR-015 point 10, the cookie
session and the fleet's server-sent events — served by the raw asyncio
httpd, asked by a raw client, no NATS and no Keycloak in sight.

The login itself needs no Keycloak here: the flow is driven with the
same seams the tests use for NATS and JWKS, and ``CB_CONSOLE_LOGIN_OFF``
stands the operator in (loopback only, tests and the mock).
"""
from __future__ import annotations

import asyncio
import contextlib
import base64
import dataclasses
import json
import time

import pytest

from console_server import auth, config
from console_server.app import COOKIE, Console

# an ID token as the realm sends it, already expired: the console reads
# nothing in it and hands it back to the realm as the logout's hint all
# the same (RT-6.43 step 9)
ID_TOKEN = "e30." + base64.urlsafe_b64encode(json.dumps(
    {"exp": int(time.time()) - 60}).encode()).rstrip(b"=").decode() + ".sig"

SETTINGS = config.Settings(public_url="http://127.0.0.1:8747",
                          login_off=True, nats_url="")


async def client(console: Console) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    port = console._http.bound_port
    return await asyncio.open_connection("127.0.0.1", port)


async def get(console: Console, path: str, cookie: str | None = None,
              origin: str | None = None,
              sec_fetch_site: str | None = None,
              method: str = "GET") -> tuple[int, dict[str, object], bytes]:
    reader, writer = await client(console)
    head = f"{method} {path} HTTP/1.1\r\nHost: x\r\n"
    if method == "POST":
        head += "Content-Length: 0\r\n"
    if cookie:
        head += f"Cookie: {cookie}\r\n"
    if origin:
        head += f"Origin: {origin}\r\n"
    if sec_fetch_site:
        head += f"Sec-Fetch-Site: {sec_fetch_site}\r\n"
    writer.write((head + "\r\n").encode())
    raw = await asyncio.wait_for(_read_answer(reader), 5.0)
    writer.close()
    return raw


async def _read_answer(reader: asyncio.StreamReader
                       ) -> tuple[int, dict[str, object], bytes]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, object] = {k.strip().lower(): v.strip()
                                  for k, v in (l.partition(":")[0::2]
                                               for l in lines[1:-1])}
    cookies = [v.strip() for l in lines[1:-1]
               if l.split(":")[0].strip().lower() == "set-cookie"
               for v in [l.partition(":")[2]]]
    headers["__set-cookie__"] = cookies
    if headers.get("content-type") == "text/event-stream":
        return status, headers, b""  # the stream holds the connection
    if headers.get("content-type").endswith("json"):  # type: ignore[union-attr]
        assert int(headers["content-length"]) > 0
    body = await reader.readexactly(int(headers.get("content-length", "0")))
    return status, headers, body


@pytest.fixture
async def console() -> Console:
    c = Console(SETTINGS)
    await c.start()
    try:
        yield c
    finally:
        await c.stop()


async def test_healthz(console: Console) -> None:
    status, headers, body = await get(console, "/healthz")
    assert status == 200
    assert body == b"ok\npin: no pin\nmarketplace: off"   # the pin's state is named (RT-6.48)


async def test_me_answers_the_stand_in_operator(console: Console) -> None:
    status, _headers, body = await get(console, "/v1/me")
    assert status == 200
    doc = json.loads(body)
    assert doc["username"] == "nobody"
    assert doc["display_name"]
    assert doc["groups"] == []
    # RT-6.43 step 14: the stand-in signed in "now", so its login is fresh for the
    # whole window, and the page knows the way to a fresh login
    assert 590 <= doc["login_fresh_sec"] <= 600
    assert doc["fresh_login"] == "/login?fresh=1"


async def test_asks_and_stats_answer_empty_until_nats_carries_them(
        console: Console) -> None:
    """RT-6.43 steps 6 and 8: no ask record, no asks; no STATS line, every value n/a."""
    status, _headers, body = await get(console, "/v1/asks")
    assert status == 200 and json.loads(body) == []
    status, _headers, body = await get(console, "/v1/stats")
    reports = json.loads(body)
    assert status == 200 and [r["id"] for r in reports] == ["activity", "share-per-version", "asks", "asks-before",
                                                                 "traffic-by-category", "tokens-by-category"]
    assert all(f["value"] is None for r in reports for f in r["fields"])
    # the per-agent rows: none without the operator's anchor (ADR-015 point 15)
    status, _headers, body = await get(console, "/v1/agent-stats")
    assert status == 200 and json.loads(body) == []
    # the theft notices (RT-6.34): none without the operator's own anchor
    status, _headers, body = await get(console, "/v1/notices")
    assert status == 200 and json.loads(body) == []


async def test_groups_answer_empty_and_refuse_an_unknown_grouping(console: Console) -> None:
    """RT-6.43 step 11, #283: the groups of an empty fleet are none, the panel's numbers zero; a grouping or scope
    that does not exist is a 400, never a guess."""
    status, _headers, body = await get(console, "/v1/groups?by=status&scope=everyone")
    doc = json.loads(body)
    assert status == 200 and doc["groups"] == [] and doc["glance"]["flock"]["total"] == 0
    assert doc["glance"]["mine"]["tokens"] is None  # n/a, never 0
    for bad in ("/v1/groups?by=colour", "/v1/groups?scope=all"):
        status, _headers, _body = await get(console, bad)
        assert status == 400, bad


async def test_graph_of_an_empty_fleet_and_refuse_an_unknown_scope(console: Console) -> None:
    """#353: the graph beside the list is empty for an empty fleet; a scope that does not
    exist is a 400, as for the list's groups."""
    status, _headers, body = await get(console, "/v1/graph?scope=everyone")
    assert status == 200
    assert json.loads(body) == {"nodes": [], "edges": []}
    status, _headers, _body = await get(console, "/v1/graph?scope=all")
    assert status == 400


async def test_goals_answer_empty_with_a_reason_and_refuse_an_unknown_grouping(console: Console) -> None:
    """#326, RT-6.43 step 13: without a goals consumer for the login no record arrives; the
    answer is empty and says why, never a goal at 0; an unknown grouping or scope is a 400."""
    status, _headers, body = await get(console, "/v1/goals?by=home&scope=everyone")
    doc = json.loads(body)
    assert status == 200 and doc["groups"] == [] and doc["finished"] == []
    assert doc["reading"]["reason"]
    for bad in ("/v1/goals?by=status", "/v1/goals?scope=all"):
        status, _headers, _body = await get(console, bad)
        assert status == 400, bad


async def test_goals_answer_the_records_of_the_homes_in_view(console: Console) -> None:
    """#326, RT-6.43 step 13: the route answers what the session's book holds for a home in
    view, grouped as asked; the reader of the stand-in is off, which the reason says."""
    from choirbus.natsbus import encode_claim
    from test_asks_stats import A, ack, fleet_with
    view = console.standin
    view.fleet = fleet_with()
    view.fleet.on_delivery(f"presence.member.dev.{A}", encode_claim(),
                           ack("PRESENCE", "console", 50, 1764061800.0), "PRESENCE", "console")
    body = json.dumps({"v": 1, "home": "dev", "by": A, "at": "2025-11-25T09:10:00Z",
                       "goals": [{"id": "g", "title": "A goal", "state": "active",
                                  "estimate": {"percent": 40}}]}).encode()
    assert view.goal_book.on_delivery("goals.dev.v1", body, ack("GOALS", "c", 1, 1764061800.0), "c")
    status, _headers, raw = await get(console, "/v1/goals?by=none&scope=everyone")
    doc = json.loads(raw)
    assert status == 200 and doc["groups"][0]["goals"][0]["estimate"]["percent"] == 40
    assert doc["reading"]["records"] == 1 and "not reading" in doc["reading"]["reason"]


async def test_threads_answer_an_empty_page(console: Console) -> None:
    status, _headers, body = await get(console, "/v1/threads/anything")
    assert status == 200
    assert json.loads(body) == {"posts": [], "next": None}


async def test_fleet_streams_sse(console: Console) -> None:
    reader, writer = await client(console)
    writer.write(b"GET /v1/fleet HTTP/1.1\r\nHost: x\r\n\r\n")
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
    assert b"Content-Type: text/event-stream" in head
    # with CB_CONSOLE_NATS_URL unset the console serves an honest empty fleet
    line = await asyncio.wait_for(reader.readline(), 5.0)
    event = json.loads(line[len(b"data: "):])
    assert event == {"type": "snapshot", "cards": []}
    writer.close()


async def test_static_web_and_no_traversal(console: Console) -> None:
    object.__setattr__(console.settings, "web_dir", "")  # nothing set: 404
    status, _headers, body = await get(console, "/")
    assert status == 404

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = __import__("pathlib").Path(tmp)
        (root / "index.html").write_text("<html>Choirbus</html>")
        (root / "assets").mkdir()
        (root / "assets" / "app.js").write_text("console.log(1)")
        object.__setattr__(console.settings, "web_dir", str(root))
        status, h, body = await get(console, "/")
        assert status == 200 and b"Choirbus" in body
        # the page's own logout POST must carry its Origin: no-referrer
        # would make the browser send `Origin: null` (RT-6.43 step 9)
        assert h.get("referrer-policy") == "same-origin"
        status, h, body = await get(console, "/assets/app.js")
        assert status == 200 and body == b"console.log(1)"
        assert h.get("referrer-policy") == "same-origin"
        # ..%2f stays outside the built app: no traversal, the app again
        status, _h, body = await get(console, "/%2e%2e/etc/passwd")
        assert status in (404, 200)
        if status == 200:
            assert body == b"<html>Choirbus</html>"


async def test_every_v1_route_answers_401_without_a_session() -> None:
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")
    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        for path in ("/v1/me", "/v1/asks", "/v1/notices", "/v1/stats", "/v1/agent-stats", "/v1/groups",
                     "/v1/graph", "/v1/goals", "/v1/threads/x"):
            status, headers, _b = await get(c, path)
            assert status == 401, path
            assert headers.get("cache-control") == "no-store", path
            assert "nosniff" in headers.get("x-content-type-options", ""), path
        # RT-6.34, the console's one write: from the page's own Origin, a well-formed
        # key, but no session (none, or a cookie the server never issued): 401
        for cookie in (None, "choirbus_session=forged"):
            status, headers, _b = await get(c, "/v1/notices/confirm?id=k3x9q2m4n5p6r7s8", cookie=cookie,
                                            origin="http://127.0.0.1:8747", method="POST")
            assert status == 401, cookie
            assert headers.get("cache-control") == "no-store", cookie
        status, _h, _b = await get(c, "/")
        assert status == 303  # the browser app goes to the login first
    finally:
        await c.stop()


async def test_a_fleet_stream_counts_per_session() -> None:
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")
    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        token = c.sessions.issue(auth.Operator(operator=True, username="dion", display="d",
                                               groups=("operators",)), 3600)
        cookie = f"choirbus_session={token}"
        # four open tabs: each holds its stream (a closed one would free
        # its slot at once, RT-6.43 step 4)
        tabs = [await _open_stream(c, cookie) for _ in range(4)]
        assert all(status == 200 for status, _w in tabs)
        # the fifth stream of the same operator answers 429
        status, writer = await _open_stream(c, cookie)
        assert status == 429
        writer.close()
        for _s, w in tabs:
            w.close()
    finally:
        await c.stop()


async def _open_stream(c: Console, cookie: str) -> tuple[int, asyncio.StreamWriter]:
    """A browser tab's fleet stream: its status once the head is in; the
    connection stays open until the caller closes it."""
    reader, writer = await asyncio.open_connection("127.0.0.1", c._http.bound_port)
    writer.write(f"GET /v1/fleet HTTP/1.1\r\nHost: x\r\nCookie: {cookie}\r\n\r\n".encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
    return int(head.split(b"\r\n")[0].split()[1]), writer


async def _until(cond, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "condition not met in time"
        await asyncio.sleep(0.01)


async def test_a_closed_tab_frees_its_stream_slot_at_once() -> None:
    """RT-6.43 step 4, #367: a browser sends nothing after its request on a
    stream, so its close (a reload, a closed tab) ends the stream at once,
    not at the next keep-alive beat: the session's stream count goes back
    down within well under SSE_KEEPALIVE_SEC, and the next page's streams
    get no 429."""
    from console_server import httpd
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        token = c.sessions.issue(auth.Operator(operator=True, username="dion", display="d",
                                               groups=("operators",)), 3600)
        cookie = f"choirbus_session={token}"
        tabs = [await _open_stream(c, cookie) for _ in range(4)]
        assert all(status == 200 for status, _w in tabs)
        assert c._streams[token] == 4
        loop = asyncio.get_running_loop()
        start = loop.time()
        for _s, w in tabs:  # four reloads: each closes right after the head
            w.close()
        await _until(lambda: token not in c._streams, httpd.SSE_KEEPALIVE_SEC / 3)
        assert loop.time() - start < httpd.SSE_KEEPALIVE_SEC / 3
        # the next page's streams: four again, no 429; the cap still holds
        tabs = [await _open_stream(c, cookie) for _ in range(4)]
        assert [status for status, _w in tabs] == [200] * 4
        status, writer = await _open_stream(c, cookie)
        assert status == 429
        writer.close()
        for _s, w in tabs:
            w.close()
    finally:
        await c.stop()


class _Writer:
    """A stream writer that keeps what it was given; ``drain`` as told."""

    def __init__(self, drain=None) -> None:
        self.out = bytearray()
        self._drain = drain

    def write(self, data: bytes) -> None:
        self.out += data

    async def drain(self) -> None:
        if self._drain is not None:
            await self._drain()

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass

    def get_extra_info(self, name: str, default=None):
        return ("127.0.0.1", 1) if name == "peername" else default


async def _reset() -> None:
    raise ConnectionResetError("the browser reset the connection")


async def _stall() -> None:
    await asyncio.Event().wait()


@pytest.mark.parametrize("drain", [_reset, _stall], ids=["reset", "drain past DRAIN_SEC"])
async def test_a_browser_gone_before_the_first_event_still_tears_down(
        drain, monkeypatch: pytest.MonkeyPatch) -> None:
    """#367: the head and the first event sit inside the teardown's reach, so
    a browser gone before them leaves no stream counted (RT-6.43 step 4)."""
    from console_server import httpd
    monkeypatch.setattr(httpd, "DRAIN_SEC", 0.05)
    torn: list[int] = []

    async def handler(route, query, headers):
        return httpd.SSE(first={"type": "snapshot", "cards": []},
                         changes=asyncio.Event(), teardown=lambda: torn.append(1))
    server = httpd.Httpd(handler=handler)
    reader = asyncio.StreamReader()
    reader.feed_data(b"GET /v1/fleet HTTP/1.1\r\nHost: x\r\n\r\n")
    await asyncio.wait_for(server._serve(reader, _Writer(drain)), 2.0)  # type: ignore[arg-type]
    assert torn == [1]


async def test_the_stream_loop_ends_when_the_reader_ends() -> None:
    """RT-6.43 step 4: EOF on the reader (a closed tab) ends the stream at
    once, with nothing more written; a reset likewise, and its error is
    retrieved, never logged as "never retrieved"."""
    from console_server import httpd
    loop = asyncio.get_running_loop()
    logged: list[dict] = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: logged.append(ctx))
    try:
        for end in ("eof", "reset"):
            reader = asyncio.StreamReader()
            writer = _Writer()
            sse = httpd.SSE(first={}, changes=asyncio.Event())
            task = asyncio.create_task(httpd.stream_loop(writer, sse, reader))  # type: ignore[arg-type]
            await asyncio.sleep(0.05)
            assert not task.done()
            if end == "eof":
                reader.feed_eof()
            else:
                reader.set_exception(ConnectionResetError())
            await asyncio.wait_for(task, 1.0)
            assert bytes(writer.out) == b"", end
            del task
        import gc
        gc.collect()
        await asyncio.sleep(0)
        assert logged == []
    finally:
        loop.set_exception_handler(old)


@pytest.mark.parametrize("with_reader", [True, False], ids=["reader", "no reader"])
async def test_the_stream_loop_keeps_its_beat_events_and_alive(
        with_reader: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Watching the reader changes nothing else: the plain keep-alive beat,
    the beat's events, a change's snapshot, and ``alive`` ending the stream
    at a beat — with an open reader as without one (other callers)."""
    from console_server import httpd
    monkeypatch.setattr(httpd, "SSE_KEEPALIVE_SEC", 0.05)
    state = {"alive": True}
    aged: list[dict] = []
    sse = httpd.SSE(first={}, changes=asyncio.Event(),
                    snapshot=lambda: [{"type": "snapshot", "cards": []}],
                    alive=lambda: state["alive"],
                    beat=lambda: [aged.pop()] if aged else [])
    writer = _Writer()
    reader = asyncio.StreamReader() if with_reader else None
    task = asyncio.create_task(httpd.stream_loop(writer, sse, reader))  # type: ignore[arg-type]
    await _until(lambda: b": keep-alive\n\n" in writer.out)
    aged.append({"type": "card", "card": {"name": "a", "state": "offline"}})
    await _until(lambda: b'data: {"type":"card"' in writer.out)
    sse.changes.set()
    await _until(lambda: b'data: {"type":"snapshot"' in writer.out)
    assert not task.done()
    state["alive"] = False
    await asyncio.wait_for(task, 1.0)


async def test_a_change_during_a_beat_is_sent_as_a_snapshot_next() -> None:
    """A fleet change that lands after the wait timed out but before the
    beat is written (here: while ``alive`` is asked) is not cleared by the
    beat: the next wake sends its snapshot (RT-6.43 step 4)."""
    from console_server import httpd
    changes = asyncio.Event()
    beats = {"n": 0}

    def alive() -> bool:
        if beats["n"] == 0:
            changes.set()  # the change arrives between the timeout and the beat
        return True

    def beat() -> list[dict]:
        beats["n"] += 1
        return []

    sse = httpd.SSE(first={}, changes=changes,
                    snapshot=lambda: [{"type": "snapshot", "cards": []}],
                    alive=alive, beat=beat)
    writer = _Writer()
    old = httpd.SSE_KEEPALIVE_SEC
    httpd.SSE_KEEPALIVE_SEC = 0.05
    try:
        task = asyncio.create_task(httpd.stream_loop(writer, sse))  # type: ignore[arg-type]
        await _until(lambda: b'data: {"type":"snapshot"' in writer.out)
        assert beats["n"] == 1, "the snapshot came at the wake right after the beat"
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    finally:
        httpd.SSE_KEEPALIVE_SEC = old


async def test_unknown_route_is_not_found(console: Console) -> None:
    status, _headers, _body = await get(console, "/nowhere")
    assert status == 404


async def test_the_login_flow_sets_the_cookie(tmp_path) -> None:
    """The driven flow: a state redirects to Keycloak, the callback's code
    becomes a verified operator and a cookie; every step with forged input
    is refused."""
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs",
                                 end_session="http://127.0.0.1:8747/kc/logout")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        assert issuer == settings.issuer
        return c.endpoints
    await c.start(discover=fake_discover)
    try:
        # /v1/me without a cookie: login required
        status, _h, _b = await get(c, "/v1/me")
        assert status == 401

        status, headers, _b = await get(c, "/login")
        assert status == 303
        where = headers.get("location", "")
        assert "code_challenge_method=S256" in where
        set_cookies = [v for v in headers["__set-cookie__"]  # type: ignore[union-attr]
                       if isinstance(v, str)]
        flow = next((v for v in set_cookies if v.startswith("choirbus_flow_")), "")
        assert "HttpOnly" in flow and "Path=/callback" in flow and "SameSite=Lax" in flow

        # the forged callback: no state this console issued, so a fresh login
        # (RT-6.43 step 1, #526), never a session
        status, headers_f, _b = await get(c, "/callback?code=x&state=forged")
        assert status == 303 and headers_f["location"] == "/login?restarted=1"

        # the real one, driven: the state is in the redirect
        from urllib.parse import parse_qs, urlsplit
        state = parse_qs(urlsplit(where).query)["state"][0]
        assert state in c._pending

        verified = auth.Operator(operator=True, username="dion", display="D", groups=("operators",))
        import unittest.mock as mock

        async def fake_exchange(*args, **kwargs):
            return auth.Tokens(access="a-token", refresh="r-token", id_token=ID_TOKEN)

        async def fake_verify(*args, **kwargs):
            return verified

        with mock.patch.object(auth, "exchange", fake_exchange), \
                mock.patch.object(auth, "verify", fake_verify):
            # without the flow cookie a state is not ours: a fresh login, and
            # the state is spent (the restart's own check, below)
            status, h2, _b = await get(c, "/login")
            other = parse_qs(urlsplit(str(h2["location"])).query)["state"][0]
            status, _h, _b = await get(c, f"/callback?code=x&state={other}")
            assert status == 303 and _h["location"] == "/login?restarted=1"
            assert other not in c._pending
            status, headers, _b = await get(c, f"/callback?code=x&state={state}",
                                            cookie=flow.split(";")[0])
        assert status == 303
        cookies = [v for v in headers["__set-cookie__"]  # type: ignore[union-attr]
                   if v.startswith(COOKIE + "=")]
        assert len(cookies) == 1
        cookie = cookies[0]
        assert "HttpOnly" in cookie
        # the cookie holds the session: /v1/me names the operator
        status, _h, body = await get(c, "/v1/me",
                                     cookie=cookie.split(";")[0])
        assert status == 200
        assert json.loads(body)["username"] == "dion"

        # logout ends the session on the server: the cookie, even copied,
        # is worthless afterwards
        status, headers, _b = await get(c, "/logout", cookie=cookie.split(";")[0],
                                        method="POST")
        assert status == 303
        status, _h, _b = await get(c, "/v1/me", cookie=cookie.split(";")[0])
        assert status == 401
        # RT-6.43 step 9: and then the realm's session, with the login's ID
        # token as the hint and the console's own address to come back to
        where = str(headers["location"])
        assert where.startswith("http://127.0.0.1:8747/kc/logout?client_id=console")
        query = parse_qs(urlsplit(where).query)
        assert query["post_logout_redirect_uri"] == ["http://127.0.0.1:8747/"]
        assert query["id_token_hint"] == [ID_TOKEN]
        # the hint is in the URL: no cache keeps it, no Referer carries it on
        assert headers.get("cache-control") == "no-store"
        assert headers.get("referrer-policy") == "no-referrer"
        # a second logout (the session already gone, as after a restart):
        # still the realm's logout, without a hint
        status, headers, _b = await get(c, "/logout", cookie=cookie.split(";")[0],
                                        method="POST")
        assert status == 303
        where = str(headers["location"])
        assert where.startswith("http://127.0.0.1:8747/kc/logout?")
        assert "id_token_hint" not in where
    finally:
        await c.stop()


# --- RT-6.43 step 1: the login's restart (#526) -----------------------------------


class Browser:
    """A cookie jar as a browser keeps it: by name and path, a Max-Age=0
    expiring, each request sending the cookies its path matches."""

    def __init__(self) -> None:
        self.jar: dict[tuple[str, str], str] = {}

    def take(self, headers: dict[str, object]) -> None:
        for line in headers["__set-cookie__"]:  # type: ignore[union-attr]
            first, *attrs = [part.strip() for part in str(line).split(";")]
            name, _, value = first.partition("=")
            bits = dict(a.partition("=")[0::2] for a in attrs)
            key = (name, bits.get("Path", "/"))
            if bits.get("Max-Age") == "0":
                self.jar.pop(key, None)
            else:
                self.jar[key] = value

    def sends(self, path: str) -> str | None:
        hits = [f"{n}={v}" for (n, p), v in self.jar.items()
                if p == "/" or path == p or path.startswith(p + "/")]
        return "; ".join(hits) or None

    def names(self, prefix: str) -> list[str]:
        return sorted(n for (n, _p) in self.jar if n.startswith(prefix))

    async def go(self, c: Console, url: str) -> tuple[int, dict[str, object], bytes]:
        from urllib.parse import urlsplit
        status, headers, body = await get(c, url, cookie=self.sends(urlsplit(url).path))
        self.take(headers)
        return status, headers, body

    async def login(self, c: Console, url: str = "/login") -> str:
        """/login, as the web app sends the person there (or a restart's
        redirect): the state Keycloak will hand back."""
        from urllib.parse import parse_qs, urlsplit
        status, headers, _b = await self.go(c, url)
        assert status == 303
        return parse_qs(urlsplit(str(headers["location"])).query)["state"][0]


CODE = "the-code-0123456789"


@pytest.fixture
async def kc() -> Console:
    """A console with a login (no Keycloak: the callback's seams are patched)."""
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        yield c
    finally:
        await c.stop()


class Realm:
    """auth.exchange and auth.verify patched: counts the exchanges, refuses
    the code or the operator when told."""

    def __init__(self, code: Exception | None = None, person: Exception | None = None):
        self.exchanged: list[str] = []
        self.code, self.person = code, person

    def __enter__(self) -> "Realm":
        import unittest.mock as mock

        async def exchange(_e, _c, _r, code, _v, *a, **k):
            self.exchanged.append(code)
            if self.code:
                raise self.code
            return auth.Tokens(access="a-token", refresh="r-token", id_token=ID_TOKEN)

        async def verify(*a, **k):
            if self.person:
                raise self.person
            return auth.Operator(operator=True, username="dion", display="D", groups=("operators",))
        self._patches = [mock.patch.object(auth, "exchange", exchange),
                         mock.patch.object(auth, "verify", verify)]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


def _expire(c: Console, state: str) -> None:
    c._pending[state] = c._pending[state]._replace(until=time.time() - 1)


def _error_page(status: int, headers: dict[str, object], body: bytes) -> None:
    assert "location" not in headers  # no redirect, so no loop
    assert str(headers["content-type"]).startswith("text/html")
    assert b'<a href="/login">Sign in again</a>' in body
    assert b"<script" not in body
    assert "script-src" not in str(headers["content-security-policy"])


async def test_an_expired_state_restarts_the_login_once(kc: Console, caplog) -> None:
    """RT-6.43 step 1: the idle tab's login, finished after its state's
    window, starts a fresh login (new state) with the guard set."""
    caplog.set_level("INFO")
    b = Browser()
    state = await b.login(kc)
    _expire(kc, state)
    with Realm() as realm:
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 303 and headers["location"] == "/login?restarted=1"
    assert realm.exchanged == []  # never the old flow's code
    assert ("choirbus_restart", "/callback") in b.jar
    guard = next(v for v in headers["__set-cookie__"]  # type: ignore[union-attr]
                 if v.startswith("choirbus_restart="))
    for bit in ("HttpOnly", "SameSite=Lax", "Path=/callback", "Max-Age=60"):
        assert bit in guard
    assert b.names("choirbus_flow_") == []  # its own cookie gone
    assert state not in kc._pending
    assert "unknown or expired login state" in caplog.text
    assert state not in caplog.text and state[:8] not in caplog.text
    assert CODE not in caplog.text


async def test_a_restart_then_the_login_succeeds(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    _expire(kc, state)
    with Realm() as realm:
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
        assert headers["location"] == "/login?restarted=1"
        fresh = await b.login(kc, str(headers["location"]))
        assert fresh != state
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={fresh}")
    assert status == 303 and headers["location"] == "/"
    assert realm.exchanged == [CODE]
    assert (COOKIE, "/") in b.jar
    assert ("choirbus_restart", "/callback") not in b.jar  # the guard cleared
    assert b.names("choirbus_flow_") == [] and ("choirbus_logins", "/") not in b.jar


async def test_two_tabs_both_reach_a_session(kc: Console) -> None:
    """Two concurrent logins of one browser: each has its own cookie, neither
    overwrites the other's."""
    b = Browser()
    first, second = await b.login(kc), await b.login(kc)
    assert len(b.names("choirbus_flow_")) == 2
    with Realm() as realm:
        status, headers, _b = await b.go(kc, f"/callback?code=one&state={first}")
        assert status == 303 and headers["location"] == "/"
        status, headers, _b = await b.go(kc, f"/callback?code=two&state={second}")
        assert status == 303 and headers["location"] == "/"
    assert realm.exchanged == ["one", "two"]
    status, _h, _b = await b.go(kc, "/v1/me")
    assert status == 200


async def test_a_refused_code_shows_the_error_page_without_restart(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    with Realm(code=auth.Refused("token endpoint refused the code")):
        status, headers, body = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 400
    _error_page(status, headers, body)
    assert b"The login expired or was already used." in body
    # the callback deletes its own cookie on a failure too
    assert b.names("choirbus_flow_") == [] and ("choirbus_restart", "/callback") not in b.jar
    expired = [v for v in headers["__set-cookie__"]  # type: ignore[union-attr]
               if v.startswith(f"choirbus_flow_{state[:8]}=")]
    assert expired and "Max-Age=0" in expired[0] and "Path=/callback" in expired[0]


async def test_a_refused_token_is_a_403_without_restart(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    with Realm(person=auth.Refused("token without a sub")):
        status, headers, body = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 403
    _error_page(status, headers, body)
    assert b"could not accept this login" in body
    assert b.names("choirbus_flow_") == []


async def test_keycloaks_error_shows_the_page_without_restart(kc: Console, caplog) -> None:
    caplog.set_level("INFO")
    b = Browser()
    state = await b.login(kc)
    with Realm() as realm:
        status, headers, body = await b.go(
            kc, f"/callback?error=access_denied&error_description=x&state={state}")
    _error_page(status, headers, body)
    assert b"access_denied" in body and realm.exchanged == []
    assert state not in kc._pending and b.names("choirbus_flow_") == []
    assert "access_denied" in caplog.text and state not in caplog.text


async def test_a_second_failure_after_a_restart_shows_the_page(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    _expire(kc, state)
    status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert headers["location"] == "/login?restarted=1"
    again = await b.login(kc, str(headers["location"]))
    _expire(kc, again)
    status, headers, body = await b.go(kc, f"/callback?code={CODE}&state={again}")
    assert status == 400
    _error_page(status, headers, body)
    # the link starts afresh: the guard is cleared with the page
    assert ("choirbus_restart", "/callback") not in b.jar


async def test_the_flow_cookies_and_states_are_capped(kc: Console, monkeypatch) -> None:
    from console_server import app
    # the cap holds every state the rate lets in within a state's life
    assert app.STATE_TTL == 1800.0 and app.STATE_MAX == 16 * 30 == 480
    b = Browser()
    states = [await b.login(kc) for _ in range(5)]
    # a browser holds at most four; the oldest is gone, here and on the server
    assert b.names("choirbus_flow_") == sorted(f"choirbus_flow_{s[:8]}" for s in states[1:])
    assert states[0] not in kc._pending
    assert all(s in kc._pending for s in states[1:])
    browser, listed = b.jar[("choirbus_logins", "/")].split(".", 1)
    assert len(browser) == 22 and listed == ".".join(s[:8] for s in states[1:])
    assert {kc._pending[s].browser for s in states[1:]} == {browser}
    flow = next(v for v in (await get(kc, "/login"))[1]["__set-cookie__"]  # type: ignore[union-attr]
                if v.startswith("choirbus_flow_"))
    for bit in ("HttpOnly", "SameSite=Lax", "Path=/callback", "Max-Age=1800"):
        assert bit in flow
    # the overall cap: the oldest dropped, never all
    monkeypatch.setattr(app, "STATE_MAX", 3)
    kc._pending.clear()
    kc._state_rate.clear()
    states = [await Browser().login(kc) for _ in range(5)]
    assert len(kc._pending) == 3
    assert list(kc._pending) == states[2:]


def test_the_flow_cookie_is_secure_as_the_session_is() -> None:
    https = Console(config.Settings(public_url="https://console.example", nats_url=""))
    plain = Console(config.Settings(public_url="http://127.0.0.1:8747", nats_url=""))
    assert "Secure" in https._cookie("choirbus_flow_abcdefgh", "v", 1800, "/callback")
    assert "Secure" not in plain._cookie("choirbus_flow_abcdefgh", "v", 1800, "/callback")


async def test_the_state_is_single_use(kc: Console) -> None:
    """Replaying the callback URL never reaches the old code again."""
    b = Browser()
    state = await b.login(kc)
    url = f"/callback?code={CODE}&state={state}"
    with Realm() as realm:
        status, headers, _b = await b.go(kc, url)
        assert headers["location"] == "/"
        status, headers, _b = await b.go(kc, url)
    assert status == 303 and headers["location"] == "/login?restarted=1"  # a fresh login
    assert realm.exchanged == [CODE]


async def test_a_foreign_state_restarts_into_the_browsers_own_login(kc: Console) -> None:
    """Someone else's state and code, followed by this browser (no cookie of
    that login, or one of its name with another value): a fresh login of this
    browser's own person, never a session from that code."""
    other = Browser()
    state = await other.login(kc)
    victim = Browser()
    label = f"choirbus_flow_{state[:8]}"
    real = other.jar[(label, "/callback")]
    victim.jar[(label, "/callback")] = real[:-1] + ("A" if real[-1] != "A" else "B")
    with Realm() as realm:
        status, headers, _b = await victim.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 303 and headers["location"] == "/login?restarted=1"
    assert realm.exchanged == [] and (COOKIE, "/") not in victim.jar
    assert state not in kc._pending  # that code's login is spent too
    status, headers, _b = await victim.go(kc, "/login")
    assert str(headers["location"]).startswith("http://127.0.0.1:8747/kc/auth")


async def test_a_browser_without_cookies_restarts_once(kc: Console) -> None:
    """RT-6.43 step 1: the server's own mark, not a cookie, holds the restart
    to one per login started: a browser that keeps no cookie (or an <img> of
    another site) following every redirect restarts once, then sees the page."""
    from urllib.parse import parse_qs, urlsplit
    for first in ("/login", "/callback?code=x&state=nobody-knows-this-state"):
        url, restarts, page = first, 0, None
        with Realm() as realm:
            for _ in range(10):
                status, headers, body = await get(kc, url)  # never a cookie
                where = str(headers.get("location", ""))
                if url.startswith("/callback") and status == 303:
                    restarts += 1
                    url = where
                elif url.startswith("/login"):
                    state = parse_qs(urlsplit(where).query)["state"][0]
                    url = f"/callback?code={CODE}&state={state}"  # Keycloak's SSO
                else:
                    page = (status, headers, body)
                    break
        assert restarts == 1 and page is not None, first
        _error_page(*page)
        assert realm.exchanged == []


async def test_restarted_sent_by_the_client_only_makes_it_stricter(kc: Console) -> None:
    """``restarted=1`` is a flag anyone can send: it never grants a restart,
    it only turns the first failure into the page; a good callback still logs in."""
    b = Browser()
    state = await b.login(kc, "/login?restarted=1")
    assert kc._pending[state].restarted
    b.jar.clear()  # the flow cookie lost: a plain login would restart
    status, headers, body = await b.go(kc, f"/callback?code={CODE}&state={state}")
    _error_page(status, headers, body)
    state = await b.login(kc, "/login?restarted=1")
    with Realm():
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 303 and headers["location"] == "/"


async def test_a_listed_label_never_drops_another_browsers_login(kc: Console) -> None:
    """The labels in the list cookie only expire the client's own cookies; the
    server drops a browser's oldest login by that browser's own random id."""
    victim = Browser()
    state = await victim.login(kc)
    other = Browser()
    other.jar[("choirbus_logins", "/")] = "A" * 22 + "." + ".".join([state[:8]] * 4)
    for _ in range(5):
        await other.login(kc)
    assert state in kc._pending
    assert sum(1 for row in kc._pending.values() if row.browser == "A" * 22) == 4


async def test_a_callback_without_a_code_restarts(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    status, headers, _b = await b.go(kc, f"/callback?state={state}")
    assert status == 303 and headers["location"] == "/login?restarted=1"
    assert b.names("choirbus_flow_") == []


async def test_a_busy_stream_ends_with_its_session() -> None:
    """The reviews' finding: presence heartbeats keep a stream awake, so
    the session may be checked only on every send — after a logout the
    stream closes with its next event, however busy the fleet is."""
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="nats://127.0.0.1:4")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        token = c.sessions.issue(auth.Operator(operator=True, username="dion", display="d",
                                               groups=("operators",)), 3600)
        cookie = f"choirbus_session={token}"
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", c._http.bound_port)
        writer.write(f"GET /v1/fleet HTTP/1.1\r\nHost: x\r\nCookie: {cookie}\r\n\r\n".encode())
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
        line = await asyncio.wait_for(reader.readline(), 10.0)
        assert b'"type":"snapshot"' in line
        c.fleet.synced = True
        # a busy fleet: a change arrives and is delivered…
        c.fire()
        line = await asyncio.wait_for(reader.readline(), 10.0)
        assert line.startswith(b"data: ") or line in (b"\n",)
        # …the session ends…
        c.sessions.drop(token)
        # …and the next change closes the stream, beat or no beat
        c.fire()
        raw = await asyncio.wait_for(reader.read(), 10.0)
        assert raw == b""  # closed, not another event
    finally:
        await c.stop()


async def test_a_cross_site_page_cannot_log_the_operator_out() -> None:
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        token = c.sessions.issue(auth.Operator(operator=True, username="dion", display="d",
                                               groups=("operators",)), 3600)
        cookie = f"choirbus_session={token}"
        status, _h, _b = await get(c, "/logout", cookie=cookie,
                                   origin="http://evil.example", method="POST")
        assert status == 403
        assert c.sessions.get(token) is not None  # the session stands
        # a cross-site form without Origin (an old browser): Fetch Metadata
        status, _h, _b = await get(c, "/logout", cookie=cookie,
                                   sec_fetch_site="cross-site", method="POST")
        assert status == 403
        assert c.sessions.get(token) is not None
        # a link or an <img> is a GET: the logout takes POST only (RT-6.43 step 9)
        status, headers, _b = await get(c, "/logout", cookie=cookie)
        assert status == 405 and headers.get("allow") == "POST"
        assert c.sessions.get(token) is not None
        # an opaque origin (a sandboxed frame, a page under no-referrer)
        # proves nothing: still refused
        status, _h, _b = await get(c, "/logout", cookie=cookie, origin="null",
                                   sec_fetch_site="same-origin", method="POST")
        assert status == 403
        assert c.sessions.get(token) is not None
        # the console's own origin (or none, a typed address bar) is fine:
        # what a browser sends for the top bar's form under the pages'
        # same-origin policy; a realm without an end-session endpoint: a
        # page that starts no login (/login would come straight back in
        # through the open SSO)
        status, headers, body = await get(c, "/logout", cookie=cookie,
                                          origin="http://127.0.0.1:8747",
                                          sec_fetch_site="same-origin", method="POST")
        assert status == 200 and "location" not in headers
        assert b"Keycloak session is still open" in body
        assert c.sessions.get(token) is None
    finally:
        await c.stop()


async def test_post_is_the_logouts_alone() -> None:
    """Only the logout takes POST; every other route stays GET, and a POST
    body beyond the small bound is refused before any handler runs."""
    c = Console(SETTINGS)
    await c.start()
    try:
        status, headers, _b = await get(c, "/v1/me", method="POST")
        assert status == 405 and headers.get("allow") == "GET"
        async def status_of(head: bytes) -> bytes:
            reader, writer = await client(c)
            writer.write(head + b"\r\n")
            line = await asyncio.wait_for(reader.readline(), 5.0)
            writer.close()
            return line.split()[1]
        start = b"POST /logout HTTP/1.1\r\nHost: x\r\n"
        assert await status_of(start + b"Content-Length: 999999\r\n") == b"413"
        assert await status_of(start + b"Content-Length: ten\r\n") == b"400"
        assert await status_of(start + b"Transfer-Encoding: chunked\r\n") == b"411"
        assert await status_of(b"PUT /logout HTTP/1.1\r\nHost: x\r\n") == b"400"
        # login off (the mock): the logout goes back to the app
        status, headers, _b = await get(c, "/logout", method="POST")
        assert status == 303 and headers.get("location") == "/"
    finally:
        await c.stop()


async def test_a_flood_of_logins_never_evicts_states() -> None:
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        status, headers, _b = await get(c, "/login")
        assert status == 303
        state_before = {k: v for k, v in c._pending.items()}
        assert state_before
        # a flood of further /login requests: refused without creating,
        # never evicting the first state
        seen_429 = False
        for _ in range(40):
            status, _h, _b = await get(c, "/login")
            if status == 429:
                seen_429 = True
                break
        assert seen_429
        for k, v in state_before.items():
            assert c._pending.get(k) == v
    finally:
        await c.stop()


async def test_transport_trouble_answers_502_and_retries() -> None:
    """The reviews' third: an unreachable issuer never ends the discovery,
    and the callback answers 502 instead of dropping the connection."""
    import httpx
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)
    calls = {"n": 0}

    async def flaky_discover(issuer: str) -> auth.Endpoints:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("issuer down")
        return auth.Endpoints(issuer=issuer,
                              authorization=f"{issuer}/auth",
                              token=f"{issuer}/token",
                              jwks=f"{issuer}/certs")
    await c.start(discover=flaky_discover)
    try:
        # before the issuer answers: /login is 503, the loop alive
        status, _h, _b = await get(c, "/login")
        assert status == 503
        assert c._discovery is not None and not c._discovery.done()
        from asyncio import sleep as asleep
        for _ in range(40):
            await asleep(0.3)
            if c.endpoints is not None:
                break
        assert c.endpoints is not None  # the loop got through
        # an /login needs its endpoints for a state
        status, _h, _b = await get(c, "/login")
        assert status == 303
        # the callback: an unreachable token endpoint answers 502
        from urllib.parse import parse_qs, urlsplit
        status, headers, _b = await get(c, "/login")
        where = headers.get("location", "")
        state = parse_qs(urlsplit(where).query)["state"][0]
        flow = next(v for v in headers["__set-cookie__"]  # type: ignore[union-attr]
                    if isinstance(v, str) and v.startswith("choirbus_flow_"))
        import unittest.mock as mock

        async def dead_exchange(*args, **kwargs):
            raise httpx.ConnectError("token endpoint down")

        with mock.patch.object(auth, "exchange", dead_exchange):
            status, _h, body = await get(c, f"/callback?code=x&state={state}",
                                         cookie=flow.split(";")[0])
        assert status == 502
        # a fixed text: the exception (it may name the realm's URLs) is logged only
        assert b"token endpoint down" not in body and b"Try again in a moment." in body
    finally:
        await c.stop()


async def test_a_pending_delivery_stamps_no_sync() -> None:
    """A delivery whose replay is still behind (pending > 0) is not a
    finished replay: it stamps nothing, the probe stays red until a
    delivery with pending 0 or a create with nothing left arrives."""
    from console_server.fleet import Fleet
    f = Fleet(presence_subject="presence")
    def ack(sseq, cseq, ts, pending):
        return (f"$JS.ACK.PRESENCE.console.{sseq}.{sseq}.{cseq}.{int(ts*1e9)}.{pending}")

    # presence: pending 2 behind — not synced
    assert f.on_delivery("presence.dion.a", b'{"v":1,"status":"online"}',
                         ack(1, 1, 1000.0, 2), "PRESENCE", "console")
    assert f.synced is False and f.last_sync_at is None

    # the next delivery catches up: pending 0 — synced
    assert f.on_delivery("presence.dion.b", b'{"v":1,"status":"online"}',
                         ack(2, 2, 1001.0, 0), "PRESENCE", "console")
    assert f.synced is True and f.last_sync_at is not None


async def test_an_aged_card_reaches_the_stream_on_the_beat() -> None:
    """The keep-alive beat carries aging: a presence that the floored
    clock ages out (no delivery for it) goes to the operator as a `card`
    event — offline — within one beat, not only at the next delivery."""
    from console_server import config
    from console_server.app import Console

    c = Console(config.Settings(public_url="http://127.0.0.1:8747",
                                login_off=True,
                                nats_url="nats://127.0.0.1:4"))
    await c.start()
    try:
        import time as _t
        # an agent's presence: fresh on arrival (85 s of the 90 s window
        # gone at the anchor), so the first snapshot shows it online —
        # the beat 15 s later ages it past the window, and the diff
        # carries the offline card without any delivery
        c.fleet._presence["agent-a"] = (2000.0, "online")
        c.fleet._presence_seq["agent-a"] = (1, 2000.0)
        c.fleet.last_server_now_wall = (2000.0, _t.monotonic() - 85.0)
        c.fleet.synced = True
        token = c.sessions.issue(auth.Operator(operator=True, username="d", display="d",
                                               groups=()), 3600)
        cookie = f"choirbus_session={token}"

        reader, writer = await asyncio.open_connection(
            "127.0.0.1", c._http.bound_port)
        writer.write(("GET /v1/fleet HTTP/1.1\r\nHost: x\r\nCookie: " + cookie + "\r\n\r\n").encode())
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)

        async def events(n, timeout=35.0):
            out = []
            deadline = asyncio.get_event_loop().time() + timeout
            while len(out) < n:
                line = await asyncio.wait_for(
                    reader.readline(), deadline - asyncio.get_event_loop().time())
                if line.startswith(b"data: "):
                    out.append(json.loads(line[6:]))
                if asyncio.get_event_loop().time() > deadline:
                    break
            return out

        first = (await events(1))[0]
        assert first["type"] == "snapshot"
        assert "agent-a" in [card["name"] for card in first["cards"]]
        # the stream's seen set now holds the online card; the aging
        # happens on the floored clock as time passes — with the
        # backdated anchor the card is already offline on the next diff
        # (the beat fires at SSE_KEEPALIVE = 15 s)
        cards = await events(1)
        assert cards and cards[0]["type"] == "card"
        assert cards[0]["card"]["name"] == "agent-a"
        assert cards[0]["card"]["state"] == "offline"
        writer.close()
    finally:
        await c.stop()


async def test_a_logout_before_discovery_ends_the_console_session() -> None:
    """RT-6.43 step 9: the issuer's endpoints not in yet (Keycloak down at
    the start): the console's session ends, and a page that starts no login
    says the Keycloak session is still open."""
    settings = config.Settings(public_url="http://127.0.0.1:8747",
                               issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators",
                               nats_url="")
    c = Console(settings)

    async def never(issuer: str) -> auth.Endpoints:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")
    await c.start(discover=never)
    try:
        assert c.endpoints is None
        token = c.sessions.issue(auth.Operator(operator=True, username="dion", display="d",
                                               groups=("operators",)), 3600,
                                 id_token=ID_TOKEN)
        status, headers, body = await get(c, "/logout", cookie=f"{COOKIE}={token}",
                                          method="POST")
        assert status == 200 and "location" not in headers
        assert b"Keycloak session is still open" in body
        assert headers.get("cache-control") == "no-store"
        assert c.sessions.get(token) is None
    finally:
        await c.stop()


async def test_cache_headers_of_the_static_files(console: Console, tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>Choirbus</html>")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    object.__setattr__(console.settings, "web_dir", str(tmp_path))
    hashed = "public, max-age=31536000, immutable"
    for path, want in (("/", "no-cache"), ("/assets/app.js", hashed),
                       ("/assets/missing.js", "no-cache"),
                       ("/favicon.svg", "no-cache")):
        status, headers, _body = await get(console, path)
        assert status == 200
        assert headers["cache-control"] == want, path


async def test_build_json_is_never_served(console: Console, tmp_path) -> None:
    """#182: build.json sits beside index.html and is shown only through
    /v1/me and /metrics, behind the login — never as a file, not by a
    path that climbs out of assets/."""
    (tmp_path / "index.html").write_text("<html>Choirbus</html>")
    (tmp_path / "build.json").write_text('{"version": "9.9.9", "revision": "abcdef1"}')
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    object.__setattr__(console.settings, "web_dir", str(tmp_path))
    for path in ("/build.json", "/assets/../build.json", "/assets/../index.html",
                 "/assets/%2e%2e/build.json"):
        status, headers, body = await get(console, path)
        assert b"9.9.9" not in body and b"abcdef1" not in body, path
        assert "immutable" not in str(headers.get("cache-control")), path
        assert status in (200, 404), path
        if status == 200:
            assert body == b"<html>Choirbus</html>", path


async def test_me_carries_the_build(tmp_path) -> None:
    for web_dir, want in (("", {"version": None, "revision": None}),
                          (str(tmp_path), {"version": None, "revision": None})):
        c = Console(dataclasses.replace(SETTINGS, web_dir=web_dir))
        await c.start()
        try:
            status, _h, body = await get(c, "/v1/me")
            assert status == 200 and json.loads(body)["build"] == want
        finally:
            await c.stop()
    (tmp_path / "build.json").write_text(
        json.dumps({"version": "0.102.0", "revision": "abc1234"}))
    c = Console(dataclasses.replace(SETTINGS, web_dir=str(tmp_path)))
    await c.start()
    try:
        _s, _h, body = await get(c, "/v1/me")
        assert json.loads(body)["build"] == {"version": "0.102.0",
                                             "revision": "abc1234"}
        (tmp_path / "build.json").write_text(
            json.dumps({"version": "0.102.0", "revision": "not-hex!"}))
        assert Console(dataclasses.replace(
            SETTINGS, web_dir=str(tmp_path))).build.revision is None
    finally:
        await c.stop()


async def test_seen_takes_only_an_own_open_notice(console, monkeypatch) -> None:
    """RT-6.34, the console's one write: `POST /v1/notices/confirm?id=`. GET is 405; a
    request without the console's own Origin or from another site 403; an id that is no key
    400; another owner's or an unknown key 404 with nothing published; the own open one is
    published (the anchor from the login's own record) and answered 202 `sent`, or 200
    `confirmed` once the record came back; more than five within the window 429."""
    from console_server import notices, nats_read
    from console_server.nats_read import View

    own = "k3x9q2m4n5p6r7s8"
    other = "b000000000000002"
    view = View("presence")
    now = int(time.time())

    def put(key: str, owner: str, state: str = "open", seq: int = 1) -> None:
        rec = {"v": 1, "key": key, "kind": "session", "verdict": "copied", "iat": now,
               "exp": now + 86400, "state": state}
        if state == "confirmed":
            rec.update(confirmed_at=now, confirmed_by="u" + "a" * 55)
        ack = f"$JS.ACK.{notices.STREAM}.c.{seq}.{seq}.{seq}.{now * 10**9}.0"
        assert view.fleet.on_notice(f"$KV.{notices.BUCKET}.{notices.anchor_key(owner)}.{key}",
                                    json.dumps(rec).encode(), None, ack, "c")

    class Reader:
        anchor = "alice~example"
        sent: list[str] = []
        answer = False   # the login service writes the record confirmed

        async def confirm(self, key: str) -> bool:
            self.sent.append(key)
            if self.answer:
                put(key, self.anchor, "confirmed", seq=9)
                view.fire()
            return True

    reader = Reader()
    view.reader = reader  # type: ignore[assignment]
    put(own, "alice~example")
    put(other, "bob", seq=2)
    monkeypatch.setattr(console, "_view", lambda token: view)
    monkeypatch.setattr(nats_read, "CONFIRM_WAIT_SEC", 0.05)
    site = "http://127.0.0.1:8747"
    path = f"/v1/notices/confirm?id={own}"

    assert (await get(console, path))[0] == 405
    assert (await get(console, path, method="POST"))[0] == 403           # no Origin
    assert (await get(console, path, method="POST", origin="https://evil.example"))[0] == 403
    assert (await get(console, path, method="POST", origin=site, sec_fetch_site="cross-site"))[0] == 403
    assert (await get(console, "/v1/notices/confirm?id=nope", method="POST", origin=site))[0] == 400
    status, _h, body = await get(console, f"/v1/notices/confirm?id={other}", method="POST", origin=site)
    assert status == 404 and json.loads(body) == {"state": "unknown"}
    assert (await get(console, "/v1/notices/confirm?id=zzzzzzzzzzzzzzzz", method="POST", origin=site))[0] == 404
    assert reader.sent == []                                             # nothing went out
    status, _h, body = await get(console, path, method="POST", origin=site, sec_fetch_site="same-origin")
    assert status == 202 and json.loads(body) == {"state": "sent"} and reader.sent == [own]
    reader.answer = True
    status, _h, body = await get(console, path, method="POST", origin=site)
    assert status == 200 and json.loads(body) == {"state": "confirmed"}
    assert view.notices() == []
    # five in the window (four above), then 429
    assert (await get(console, path, method="POST", origin=site))[0] == 404   # no longer open
    assert (await get(console, path, method="POST", origin=site))[0] == 429


# --- #793: back to the page and the ask the login started from ---------------------------

async def test_the_login_returns_to_the_page_and_the_ask_it_started_from(kc: Console) -> None:
    from urllib.parse import quote
    b = Browser()
    back = "/?view=asks&ask=abc123&agent=agent-a"
    state = await b.login(kc, "/login?back=" + quote(back, safe=""))
    with Realm():
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 303 and headers["location"] == back


@pytest.mark.parametrize("back", ["https://evil.example/", "//evil.example", "/\\evil.example",
                                  "/v1/homes", "/login", "/?a=b#frag", "javascript:alert(1)",
                                  "/?" + "a" * 600, "/?x=1\n2", "/%2F%2Fevil.example",
                                  "/?a=b\r\nSet-Cookie:x"])
async def test_a_return_target_outside_the_web_app_is_refused(kc: Console, back: str) -> None:
    """No open redirect: anything but "/" and its query returns to "/"."""
    from urllib.parse import quote
    b = Browser()
    state = await b.login(kc, "/login?back=" + quote(back, safe=""))
    with Realm():
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
    assert status == 303 and headers["location"] == "/"


async def test_the_callback_never_takes_a_return_target_from_its_query(kc: Console) -> None:
    b = Browser()
    state = await b.login(kc)
    with Realm():
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}&back=%2F%3Fview%3Dasks")
    assert status == 303 and headers["location"] == "/"


async def test_a_restart_keeps_where_the_login_started_from(kc: Console) -> None:
    from urllib.parse import quote
    b = Browser()
    back = "/?view=asks&ask=abc123"
    state = await b.login(kc, "/login?back=" + quote(back, safe=""))
    _expire(kc, state)
    with Realm():
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={state}")
        assert headers["location"] == "/login?restarted=1&back=" + quote(back, safe="")
        fresh = await b.login(kc, str(headers["location"]))
        status, headers, _b = await b.go(kc, f"/callback?code={CODE}&state={fresh}")
    assert status == 303 and headers["location"] == back
