"""The console service: everything wired — settings, the NATS reader, the
fleet view, the Keycloak login, the HTTP side and the built browser app.

Read-only (ADR-015 stage 1): the only endpoints that answer with state
are reads; ``/v1/asks`` lists the open asks of the agents' ask records
and ``/v1/stats`` the two stage-1 reports from their STATS lines: shown,
never answered.
Each logged-in operator reads the bus with a NATS connection of their own
(RT-6.43): the fleet a session shows is what that person's consumers
deliver, and there is no reader before a login.

The reviews' edges, held here as invariants: the login refuses when the
operators group is unset (fail closed), a stream ends with its session
(logout and expiry), at most four login states per browser, each single-use
with an expiry (#526), and the
events are the app's own three: ``snapshot``, one ``card`` per change,
one ``drop`` per gone agent.
"""
from __future__ import annotations

import asyncio
import hmac
import html
import logging
import os
import re
import secrets
import time
from collections import deque

import httpx
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, urlsplit

from choirbus.served import Refused

from . import (answers, askcards, auth, build, config, fleet, homes, httpd, join, marketplace, notices, pin,
               served, stats_view, telemetry)
from .metrics_service import MetricsService
from .auth import Endpoints
from .fleet import Fleet
from .nats_read import PersonReader, View, reachable, tls_context

log = logging.getLogger("console")

LOGGED_OUT_LOCALLY = ("Logged out of the console. The Keycloak session is still"
                      " open: close the browser to end it.")
COOKIE = "choirbus_session"        # the session (8 h default)
# One login's binding to the browser (#526): a cookie per login, named by the
# first 8 characters of its state (a label only, never the proof: its value is
# compared whole), sent to /callback alone, so two tabs never overwrite each
# other's. The labels of the browser's open logins, oldest first, are listed in
# FLOW_LIST, which /login reads to keep at most FLOWS_PER_BROWSER of them.
FLOW_PREFIX = "choirbus_flow_"
FLOW_LIST = "choirbus_logins"
FLOWS_PER_BROWSER = 4              # a fifth login drops the browser's oldest
GUARD_COOKIE = "choirbus_restart"  # a callback restarted the login: no second
GUARD_SEC = 60                     # restart within this, the error page instead
STATE_TTL = 1800.0                 # a login state lives 30 minutes, as long as
                                   # Keycloak's login form (#526)
STATE_RATE_MAX = 16                # new states per minute; past that /login
STATE_RATE_SEC = 60.0              # answers 429 without creating one
# every state the rate allows within one state's life fits (16 a minute for 30
# minutes): a flood meets the 429 before it could evict a genuine state; the
# cap drops the oldest, never all (RISK-24)
STATE_MAX = STATE_RATE_MAX * int(STATE_TTL / STATE_RATE_SEC)
STREAMS_PER_OPERATOR = 4            # every further stream answers 429
SESSIONS_PER_OPERATOR = 4           # a fifth login closes the oldest (the
                                    # login service allows 8 per person)
REACH_CACHE_SEC = 5.0               # /healthz asks NATS at most this often
# What changes state, and so takes POST only: the logout, the owner's "Seen"
# on a theft notice (RT-6.34) and a person's answer to an agent's ask (RT-6.43
# step 14), the console's two writes to the bus, and a person's act on their
# own homes, which the login service makes (RT-6.50)
HOMES_PATH = "/v1/homes"
HOMES_ACT_PATH = "/v1/homes/act"
POST_PATHS = ("/logout", "/v1/notices/confirm", "/v1/asks/answer", HOMES_ACT_PATH)
ANSWER_PATH = "/v1/asks/answer"
HOMES_ACT_BURST = 10                # acts per person within the window (the login
HOMES_ACT_WINDOW_SEC = 10.0         # service's own bound is 2/s, burst 10)
FRESH_LOGIN = "/login?fresh=1"      # login_stale's way out: Keycloak asks for the password
CONFIRM_BURST = 5                   # "Seen" per session within the window
CONFIRM_WINDOW_SEC = 5.0
CONFIRM_SESSIONS_MAX = 1024         # sessions whose "Seen" times are kept
STATIC_TYPES = {".html": "text/html; charset=utf-8",
                ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png", ".ico": "image/x-icon",
                ".woff2": "font/woff2", ".json": "application/json"}

API_HEADERS = (("Cache-Control", "no-store"),
               ("X-Content-Type-Options", "nosniff"),
               ("Referrer-Policy", "no-referrer"),
               ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"))
# the pages: same-origin, not no-referrer. Under no-referrer a browser sends
# `Origin: null` with the page's own logout POST, which /logout refuses as
# cross-site (RT-6.43 step 9); same-origin still sends no referrer to any
# other site
STATIC_HEADERS = (("X-Content-Type-Options", "nosniff"),
                  ("Referrer-Policy", "same-origin"),
                  ("Content-Security-Policy",
                   "default-src 'self'; img-src 'self' data:;"
                   " font-src 'self' data:; base-uri 'none';"
                   " frame-ancestors 'none'"))
# #182: Vite's hashed files never change under their name; the rest
# (index.html, the fallback, the favicon) is revalidated on each load
CACHE_HASHED = (("Cache-Control", "public, max-age=31536000, immutable"),)
CACHE_REVALIDATE = (("Cache-Control", "no-cache"),)


class Console:
    def __init__(self, settings: config.Settings):
        self.settings = settings
        fleet.set_name_prefixes(settings.name_prefixes)  # the list's short names (#467)
        # the stand-in view: login off (tests and the mock) and sessions made
        # without one; nothing feeds it — every login has a view of its own
        self.telemetry = telemetry.Telemetry()   # the console's /metrics counters
        self.build = build.read(settings.web_dir)   # #182: from the image build
        self.telemetry.build = self.build
        self.standin = View(settings.presence_subject, settings.stats_subject,
                            count=self.telemetry.note_event)
        # the unattended metrics page (#158): the console's own reading on
        # the service nkey, and the scrape token that gates it; both or
        # neither, the settings check pairs them
        self.service = View(settings.presence_subject, settings.stats_subject,
                             count=self.telemetry.note_event)
        self.metrics = MetricsService(settings, self.service) if settings.metrics_nkey_file else None
        self._metrics_http: httpd.Httpd | None = None
        self.sessions = auth.Sessions()
        self.keyring = auth.Keyring()
        self.endpoints: auth.Endpoints | None = None
        self._pending: dict[str, _Login] = {}  # state → its login (#526)
        self._state_rate: deque[float] = deque()  # when states were made
        self._confirm_rate: dict[str, deque[float]] = {}  # session → its "Seen" times (RT-6.34)
        self._http: httpd.Httpd | None = None
        self._discovery: asyncio.Task | None = None  # type: ignore[type-arg]
        self._streams: dict[str, int] = {}  # session token → open streams
        self._reach: tuple[float, bool] | None = None  # (when asked, answer)
        # the served settings (RT-6.48): the pin checked once, here at the
        # start (a changed pin is a changed configuration, so a restart), the
        # answer built once, and the endpoint's own rate bound
        self.pin = pin.load(settings.pin_tag, settings.pin_commit,
                            settings.pin_tag_file, settings.release_signers_file)
        self._served = served.body(settings, self.pin)
        # Claude Code's marketplace from the same pin object, so the two cannot
        # differ, under the same rate bound (ADR-015, the addition of 2026-12-06)
        self._market = marketplace.answer(settings.marketplace_name,
                                          settings.marketplace_repo, self.pin)
        self.bound = served.Bound.of(settings.trusted_proxies)
        self._own: dict[str, Callable[[dict[str, str], dict[str, str]],
                                      Awaitable[httpd.Response]]] = {
            "/v1/notices/confirm": self._confirm_notice, ANSWER_PATH: self._answer,
            served.PATH: self._settings, marketplace.MARKETPLACE_PATH: self._marketplace,
            HOMES_PATH: self._homes_list, HOMES_ACT_PATH: self._homes_act}
        self.answer_bounds = answers.Bounds()  # RT-6.43 step 14: per person
        # the Homes page's calls to the login service as the person (RT-6.50); off
        # without its address
        self.directory = homes.Directory(settings) if settings.directory_api else None
        self._act_rate: dict[str, deque[float]] = {}  # person → their acts' times

    @property
    def fleet(self) -> Fleet:
        """The stand-in view's fleet (login off; tests)."""
        return self.standin.fleet

    @fleet.setter
    def fleet(self, value: Fleet) -> None:
        self.standin.fleet = value

    # --- the fleet's wake: every stream has its own event -----------------------------

    def fire(self) -> None:
        """The stand-in fleet changed: wake its streams, none may steal it."""
        self.standin.fire()

    def _view(self, token: str | None) -> View:
        view = self.sessions.view(token)
        return view if isinstance(view, View) else self.standin

    # --- foreign dependencies ----------------------------------------------------------

    async def start(self, discover: Callable[[str], Awaitable[Endpoints]] | None = None) -> None:
        """The HTTP side comes up first (health, the web app); the issuer's
        endpoints are then discovered, and kept for — Keycloak down at the
        start, or for a while, leaves /login a 503, never a dead console.
        ``discover`` is a seam for tests."""
        if not self.settings.login_off:
            finder = discover or auth.discover
            self._discovery = asyncio.create_task(self._discover_loop(finder),
                                                 name="console-discovery")
        self._http = httpd.Httpd(handler=self.handle,
                                 host=self.settings.listen_host,
                                 port=self.settings.listen_port)
        await self._http.start()
        if self.metrics is not None:
            # the unattended page's listener of its own: loopback by
            # default, the token page alone on it (#158). The token is read
            # here once, at the start — never lazily on a request path.
            try:
                self._scrape_token_value = Path(
                    self.settings.metrics_token_file).read_text().strip()
            except OSError:
                self._scrape_token_value = ""
                log.warning("console: the metrics scrape token is not"
                            " readable; the token path stays closed")
            host = self.settings.metrics_listen_host
            if host not in ("127.0.0.1", "::1", "localhost") and tls_context(self.settings) is None:
                log.warning("console: the metrics listener is on %s without"
                            " TLS; a non-loopback listener belongs behind"
                            " TLS", host)
            self._metrics_http = httpd.Httpd(handler=self.handle_metrics,
                                             host=host,
                                             port=self.settings.metrics_listen_port)
            await self._metrics_http.start()
            self.metrics.start()

    async def _discover_loop(self, finder: Callable[[str], Awaitable[Endpoints]]) -> None:
        while True:
            try:
                self.endpoints = await finder(self.settings.issuer)
                log.info("console: the issuer's endpoints are in")
                if not self.endpoints.end_session:
                    log.warning("console: the issuer names no end-session endpoint;"
                                " a logout leaves the Keycloak session open"
                                " (RT-6.43 step 9)")
                return
            except (auth.AuthError, httpx.HTTPError, OSError, TimeoutError) as exc:
                log.warning("console: %s; /login answers 503; retrying", exc)
                await asyncio.sleep(5.0)

    @property
    def _scrape_token(self) -> str:
        """#158: the unattended page's scrape token, read once at start; ''
        while it is off, unreadable or empty (nobody scrapes with a secret
        the operator never set)."""
        if not hasattr(self, "_scrape_token_value"):
            # start() reads it; without it the path stays closed: no secret
            # is read on a request path
            self._scrape_token_value = ""
        return self._scrape_token_value

    async def handle_metrics(self, path: str, query: dict[str, str],
                             headers: dict[str, str]) -> httpd.Response:
        """The unattended page's listener (#158): only ``GET /metrics`` with
        the scrape token answers — the service reading, aggregates only.
        Without or with a wrong token: 401, plain, no operator session here;
        any other path: 404. The operator's own page stays on the main
        listener, behind the login."""
        if path != "/metrics" or headers.get(":method", "GET") != "GET":
            self.telemetry.note(telemetry.route_bucket(path), headers.get(":method", "GET"), 404)
            return httpd.Response(status=404, body=b"not found",
                                  content_type="text/plain")
        # the token in bytes (a non-ASCII Authorization cannot raise), the
        # status counted once per answer, at it
        auth = headers.get("authorization", "").encode("utf-8", "replace")
        want = ("Bearer " + self._scrape_token).encode("utf-8", "replace")
        if not secrets.compare_digest(auth, want):
            self.telemetry.note(telemetry.route_bucket(path), "GET", 401)
            return httpd.Response(status=401, body=b"unauthorized",
                                  content_type="text/plain")
        self.telemetry.note(telemetry.route_bucket(path), "GET", 200)
        return httpd.Response(status=200,
                              body=telemetry.render(
                                  self.telemetry, self.sessions.count(),
                                  sum(self._streams.values()),
                                  [], self.service,
                                  live=bool(self.metrics and
                                             self.metrics.last_delivery > 0)).encode(),
                              content_type="text/plain; version=0.0.4; charset=utf-8",
                              headers=API_HEADERS)

    async def stop(self) -> None:
        if self._http is not None:
            await self._http.stop()
        if self.metrics is not None:
            await self.metrics.stop()
        if self._metrics_http is not None:
            await self._metrics_http.stop()
            self._metrics_http = None
        for view in self.sessions.views():
            if isinstance(view, View) and view.reader is not None:
                await view.reader.aclose()  # key and tokens dropped
        for task in (self._discovery,):
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    # --- the web side -------------------------------------------------------------------

    def base(self) -> str:
        return self.settings.public_url.rstrip("/")

    def _cookie(self, name: str, token: str, max_age: int, path: str = "/") -> str:
        bits = [f"{name}={token}", f"Path={path}", "HttpOnly", "SameSite=Lax"]
        if config.secure_cookie(self.settings):
            bits.append("Secure")
        bits.append(f"Max-Age={max_age}")
        return "; ".join(bits)

    def _cookie_value(self, headers: dict[str, str], name: str) -> str | None:
        for part in headers.get("cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return None

    def _operator(self, headers: dict[str, str]) -> auth.Operator | None:
        if self.settings.login_off:
            # tests and the mock's seam only, loopback by config: the
            # operator is a stand-in, never a logged-in person
            # (signed in "now": it holds no NATS credential, so it answers nothing)
            return auth.Operator(username="nobody", display="nobody (login off)",
                                 groups=(), auth_time=time.time(), operator=True)
        return self.sessions.get(self._cookie_value(headers, COOKIE))

    def _not_operator(self, headers: dict[str, str]) -> httpd.Response | None:
        """None for a session in the operators group; else the refusal: 401 without a
        session, 403 for a person outside the group. Today's views and every read or
        write of the bus they make stay the operators' ("Administration" until that tab
        is designed; the owner's decision, ask n1:ai-agent-bus-dev:12489); everyone
        else has the pages for their own homes (RT-6.50)."""
        person = self._operator(headers)
        if person is None:
            return _unauthorized()
        if not person.operator:
            return _not_in_group()
        return None

    def _session_token(self, headers: dict[str, str]) -> str | None:
        return self._cookie_value(headers, COOKIE)

    async def _confirm_notice(self, query: dict[str, str],
                              headers: dict[str, str]) -> httpd.Response:
        """`POST /v1/notices/confirm?id=<key>`: the owner's "Seen" on one of their theft
        notices (RT-6.34, the console's one write). The page's own fetch only: its Origin
        must be the console's and Fetch Metadata same-origin (the cookie is SameSite=Lax as
        well); a session; the id a notice key; at most CONFIRM_BURST in CONFIRM_WINDOW_SEC per
        session. The key must be an open notice of the operator's own anchor in this
        session's view, else 404 and nothing is sent; the anchor comes from the login's own
        record, never from the request. 200 `confirmed` when the record came back confirmed,
        202 `sent` when the login service has not written it yet."""
        own = urlsplit(self.settings.public_url)
        if headers.get("origin", "") != f"{own.scheme}://{own.netloc}" or \
                headers.get("sec-fetch-site", "same-origin") != "same-origin":
            return httpd.Response.text("cross-site confirmation", 403)
        if refused := self._not_operator(headers):
            return refused
        key = query.get("id", "")
        if not notices.KEY_RE.fullmatch(key):
            return httpd.Response.text("id: a notice's key", 400)
        token = self._session_token(headers) or ""
        if not self._confirm_allowed(token):
            return httpd.Response.text("too many confirmations", 429)
        state = await self._view(token).confirm_notice(key)
        if state == "unknown":
            return httpd.Response.json({"state": "unknown"}, status=404, headers=API_HEADERS)
        if state == "unavailable":
            return httpd.Response.json({"state": "unavailable"}, status=503, headers=API_HEADERS)
        return httpd.Response.json({"state": state}, status=200 if state == "confirmed" else 202,
                                   headers=API_HEADERS)

    def _same_origin(self, headers: dict[str, str]) -> bool:
        """The page's own fetch: Origin the console's own, Fetch Metadata same-origin (an
        older browser that sends none passes on the Origin alone)."""
        own = urlsplit(self.settings.public_url)
        return (headers.get("origin", "") == f"{own.scheme}://{own.netloc}"
                and headers.get("sec-fetch-site", "same-origin") == "same-origin")

    def _answer_refused(self, reason: str, status: int,
                        extra: dict[str, Any] | None = None) -> httpd.Response:
        self.telemetry.note_answer_refused(reason)
        return httpd.Response.json({"state": reason, **(extra or {})}, status=status,
                                   headers=API_HEADERS)

    async def _answer(self, query: dict[str, str],
                      headers: dict[str, str]) -> httpd.Response:
        """`POST /v1/asks/answer` (RT-6.43 step 14, #285): the operator's answer to an agent's
        open ask over NATS, published under that person's own NATS credential on
        `<bus>.ans.<home>.<anchor>`. The page's own fetch only (403), a session (401), JSON
        of at most 512 bytes (415, 413, 400), a Keycloak login of at most 10 minutes (403
        `login_stale`, with the path of a fresh login); the ask an open ask over NATS of an
        agent that names the operator as owner or trusted (404), within 24 h (410), its
        whole wording in the record, its agent reachable and on a release that reads
        answers, the choice one it offers and the card hash the one the browser showed
        (409); the login's credential still carrying its answer right, by its own record's
        `answer_until` (403 `login_stale`: the login service grants the right only from a
        login of the last 10 minutes and ends it with that window, #628); six answers a
        minute per person, one per ten seconds per person and ask (429).
        The same answer again within a minute returns the first result and publishes
        nothing. 200 `confirmed` when the agent's ask record shows it within 5 s, else 202
        `sent`: whether it approves is the asking agent's server's decision, never the
        console's. A publish NATS refuses is never `sent`: 403 `login_stale`, or 503 when the
        refusal cannot be told apart. One INFO line names home, ask, choice and anchor; never the card, a
        token, a cookie or a key."""
        if not self._same_origin(headers):
            return self._answer_refused("cross_site", 403)
        operator = self._answerer(headers)
        if isinstance(operator, httpd.Response):
            return operator
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return self._answer_refused("media_type", 415)
        raw = headers.get(":body", "").encode("latin-1")
        if len(raw) > answers.REQUEST_MAX:
            return self._answer_refused("body", 413)
        try:
            req = answers.decode_request(raw)
        except answers.BadRequest as exc:
            return self._answer_refused("body", 400, {"why": str(exc)})
        if not answers.login_fresh(operator.auth_time):
            return self._answer_refused("login_stale", 403, {"login": FRESH_LOGIN})
        who = operator.sub or operator.username
        repeated = await self._repeated(who, req)
        if repeated is not None:
            return httpd.Response.json(repeated.doc, status=repeated.status, headers=API_HEADERS)
        view = self._view(self._session_token(headers))
        state, target = view.answer_check(req)
        if target is None:
            return self._answer_refused(state, {"unknown": 404, "expired": 410}.get(state, 409))
        if not view.answer_right():
            # the credential's own record: its answer right ended, or it has none (#628)
            return self._answer_refused("login_stale", 403, {"login": FRESH_LOGIN})
        slot = self.answer_bounds.take(who, req)
        if slot is None:
            return self._answer_refused("rate", 429)
        try:
            sent = await view.answer_ask(req, target, answers.display_name(operator.display,
                                                                           operator.username))
        except BaseException:
            self.answer_bounds.forget(who, req)
            slot.cancel()
            raise
        if sent in ("unavailable", "refused"):
            return self._answer_not_sent(who, req, slot, sent)
        log.info("console answer: home %s ask %s choice %s by %s: %s", req.home, req.ask,
                 req.choice, view.anchor(), sent)
        result = answers.Result(200 if sent == "confirmed" else 202, {"state": sent})
        slot.set_result(result)
        return httpd.Response.json(result.doc, status=result.status, headers=API_HEADERS)

    def _answerer(self, headers: dict[str, str]) -> auth.Operator | httpd.Response:
        """The session's operator who may answer, or the refusal: 401 without a session,
        403 `not_operator` outside the operators group (RT-6.43 step 1)."""
        operator = self._operator(headers)
        if operator is None:
            self.telemetry.note_answer_refused("no_session")
            return _unauthorized()
        if not operator.operator:
            return self._answer_refused("not_operator", 403)
        return operator

    def _answer_not_sent(self, who: str, req: answers.Request,
                         slot: "asyncio.Future[answers.Result]", sent: str) -> httpd.Response:
        """Nothing reached the agent: never 202 `sent` (#628). NATS refused the publish (the
        credential has no answer right there: a stale login) is 403 `login_stale` with the
        path of a fresh login; no connection, or a refusal that cannot be told apart, 503.
        The next try is no repeat of this one."""
        self.answer_bounds.forget(who, req)
        if sent == "refused":
            slot.set_result(answers.Result(403, {"state": "login_stale", "login": FRESH_LOGIN}))
            return self._answer_refused("login_stale", 403, {"login": FRESH_LOGIN})
        slot.set_result(answers.Result(503, {"state": sent}))
        return self._answer_refused("unavailable", 503)

    async def _repeated(self, who: str, req: answers.Request) -> answers.Result | None:
        """The first try's result for the same answer within a minute; None when there is
        none, also when that first try was cancelled (its request ended without an answer),
        so this one goes on as a new try rather than dropping its connection."""
        first = self.answer_bounds.repeat(who, req)
        if first is None:
            return None
        try:
            return await asyncio.shield(first)
        except asyncio.CancelledError:
            if first.cancelled():
                return None
            raise

    # --- a person's own homes (RT-6.50): the login service decides, as the person ---------

    async def _as_person(self, headers: dict[str, str]
                         ) -> tuple[auth.Operator, str] | httpd.Response:
        """The session's person and a fresh access token of their own login, or the
        refusal: 501 with the page off, 401 without a session (or once its tokens are
        refused: the session ends), 502 when the realm cannot renew them."""
        if self.directory is None:
            return httpd.Response.json({"error": "the Homes page is off: the console has no"
                                        " CB_CONSOLE_DIRECTORY_API"}, 501, API_HEADERS)
        person = self._operator(headers)
        token = self._session_token(headers)
        view = self.sessions.view(token) if token else None
        keys = getattr(view, "keys", None)
        if person is None or keys is None:
            return _unauthorized()
        try:
            return person, await keys.access()
        except auth.Refused:
            assert token is not None
            self.sessions.drop(token)
            return _unauthorized()
        except (auth.AuthError, httpx.HTTPError, OSError, TimeoutError) as exc:
            log.warning("console homes: the login's tokens could not be renewed: %s",
                        type(exc).__name__)
            return httpd.Response.json({"error": "the login server did not answer"}, 502,
                                       API_HEADERS)

    async def _homes_list(self, query: dict[str, str],
                          headers: dict[str, str]) -> httpd.Response:
        """`GET /v1/homes` (RT-6.50 step 4): the person's own homes, those offered to
        them and their people's names, as the login service answers; each own home that
        is not retired with its "Add agent" join URL and commands (ADR-028 point 6)."""
        got = await self._as_person(headers)
        if isinstance(got, httpd.Response):
            return got
        person, access = got
        assert self.directory is not None
        try:
            answer = await self.directory.list(access)
        except homes.Unreachable as exc:
            log.warning("console homes: %s", exc)
            return httpd.Response.json({"error": "the login service did not answer"}, 502,
                                       API_HEADERS)
        doc = answer.doc
        if answer.status == 200 and isinstance(doc, dict):
            doc["join"] = self._home_joins(doc.get("owned"), person.username)
        return httpd.Response.json(doc, answer.status, API_HEADERS)

    def _home_joins(self, owned: Any, username: str) -> dict[str, Any]:
        """Each own home's join URL with the person's username as ?owner= and the
        commands (ADR-028 point 6); a home or username the host's parser refuses has
        none. Never a fingerprint (RT-6.48 step 2)."""
        out: dict[str, Any] = {}
        for rec in owned if isinstance(owned, list) else []:
            name = rec.get("name") if isinstance(rec, dict) else None
            if not isinstance(name, str) or rec.get("retired"):
                continue
            try:
                made = self._join(name, username)
            except Refused:
                try:
                    made = self._join(name)
                except Refused:
                    continue
            out[name] = {"url": made.url, "record": made.record or None,
                         "commands": self._join_commands(made)}
        return out

    async def _homes_act(self, query: dict[str, str],
                         headers: dict[str, str]) -> httpd.Response:
        """`POST /v1/homes/act` (RT-6.50 steps 2, 5 and 6): one act of ``homes.ACTS`` on the
        person's own home, sent to the login service as that person. The page's own fetch
        only (403), JSON of at most 4 KiB (415, 413, 400), at most HOMES_ACT_BURST acts in
        HOMES_ACT_WINDOW_SEC per person (429); the login service's status and answer as
        they come, its failure 502. One INFO line names the act, the home and the person,
        never a token."""
        if not self._same_origin(headers):
            return httpd.Response.json({"error": "cross-site request"}, 403, API_HEADERS)
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return httpd.Response.json({"error": "JSON only"}, 415, API_HEADERS)
        raw = headers.get(":body", "").encode("latin-1")
        if len(raw) > homes.REQUEST_MAX:
            return httpd.Response.json({"error": "body too large"}, 413, API_HEADERS)
        try:
            req = homes.decode(raw)
        except homes.BadAct as exc:
            return httpd.Response.json({"error": str(exc)}, 400, API_HEADERS)
        got = await self._as_person(headers)
        if isinstance(got, httpd.Response):
            return got
        person, access = got
        if not self._act_allowed(person.sub or person.username):
            return httpd.Response.json({"error": "too many requests"}, 429, API_HEADERS)
        assert self.directory is not None
        try:
            answer = await self.directory.act(access, req)
        except homes.Unreachable as exc:
            log.warning("console homes: %s %s: %s", req.act, req.home, exc)
            return httpd.Response.json({"error": "the login service did not answer"}, 502,
                                       API_HEADERS)
        log.info("console homes: %s %s by %s: %d", req.act, req.home, person.username,
                 answer.status)
        return httpd.Response.json(answer.doc, answer.status, API_HEADERS)

    def _act_allowed(self, who: str) -> bool:
        now = time.monotonic()
        if who not in self._act_rate and len(self._act_rate) >= CONFIRM_SESSIONS_MAX:
            self._act_rate.clear()
        seen = self._act_rate.setdefault(who, deque())
        while seen and now - seen[0] > HOMES_ACT_WINDOW_SEC:
            seen.popleft()
        if len(seen) >= HOMES_ACT_BURST:
            return False
        seen.append(now)
        return True

    def _confirm_allowed(self, token: str) -> bool:
        now = time.monotonic()
        if token not in self._confirm_rate and len(self._confirm_rate) >= CONFIRM_SESSIONS_MAX:
            self._confirm_rate.clear()
        seen = self._confirm_rate.setdefault(token, deque())
        while seen and now - seen[0] > CONFIRM_WINDOW_SEC:
            seen.popleft()
        if len(seen) >= CONFIRM_BURST:
            return False
        seen.append(now)
        return True

    def _data_of(self, path: str) -> Path | None:
        """A file of the built app inside web_dir, or None. No traversal."""
        if not self.settings.web_dir:
            return None
        root = Path(self.settings.web_dir).resolve()
        rel = path.lstrip("/").split("?")[0]
        if rel == "favicon.svg" or rel.startswith("assets/"):
            want = (root / rel).resolve()
            # an assets/ path stays inside assets/: `assets/../build.json`
            # must not reach the rest of the built app (#182)
            inside = root / "assets" if rel.startswith("assets/") else root
            if want.is_file() and inside in want.parents:
                return want
        return None

    def _static(self, path: str) -> httpd.Response:
        if not self.settings.web_dir:
            return httpd.Response.text("Choirbus console: no built web app set"
                                       " (CB_CONSOLE_WEB_DIR)", 404)
        root = Path(self.settings.web_dir).resolve()
        if path in ("/", ""):
            file = root / "index.html"
        else:
            file = self._data_of(path) or (root / "index.html")
        if not file.is_file():
            return httpd.Response.text("no built web app", 404)
        body = file.read_bytes()
        kind = STATIC_TYPES.get(file.suffix, "application/octet-stream")
        cache = (CACHE_HASHED if (root / "assets") in file.parents
                 else CACHE_REVALIDATE)
        return httpd.Response(status=200, body=body, content_type=kind,
                               headers=STATIC_HEADERS + cache)

    # --- the fleet stream ----------------------------------------------------------------

    def _stream(self, token: str | None) -> httpd.Response | httpd.SSE:
        """One fleet stream over SSE: the first event is a snapshot; every
        change after it is one ``card`` event per changed or new agent and
        one ``drop`` per gone agent — the app's three event shapes, and
        each stream diffs against what it sent itself. The stream ends
        with its session (logout, expiry) and counts against its cap."""
        if not self.settings.login_off:
            person = self.sessions.get(token)
            if person is None:
                return _unauthorized()
            if not person.operator:
                return _not_in_group()
        open_now = self._streams.get(token or "-", 0)
        if token and open_now >= STREAMS_PER_OPERATOR:
            return httpd.Response.json({"error": "too many fleet streams"}, 429,
                                        API_HEADERS)
        view = self._view(token)
        wake = asyncio.Event()
        view.wakes.add(wake)
        if token:
            self._streams[token] = open_now + 1

        def done() -> None:
            view.wakes.discard(wake)
            if token:
                left = self._streams.get(token, 1) - 1
                if left > 0:
                    self._streams[token] = left
                else:
                    self._streams.pop(token, None)

        sent: dict[str, dict[str, Any]] = {}

        def next_events() -> list[dict[str, Any]]:
            # the anchor decides which cards carry the last post (#201): a card
            # changes, and is sent again, when the login's own record arrives
            cards: dict[str, dict[str, Any]] = {
                c["name"]: c for c in view.fleet.cards(view.anchor())}
            if not view.fleet.synced or not sent:
                sent.clear()
                sent.update(cards)
                return [{"type": "snapshot", "cards": list(cards.values())}]
            out: list[dict[str, Any]] = [{"type": "card", "card": cards[name]}
                                    for name in sorted(cards)
                                    if cards[name] != sent.get(name)]
            out += [{"type": "drop", "name": name}
                    for name in sorted(sent) if name not in cards]
            sent.clear()
            sent.update(cards)
            return out

        first = next_events()
        return httpd.SSE(first=first[0], changes=wake, snapshot=next_events,
                         alive=(None if not token
                                else lambda: self.sessions.get(token) is not None),
                         teardown=done,
                         beat=next_events)  # the same diff, on the beat

    # --- routing ---------------------------------------------------------------------------

    async def handle(self, path: str, query: dict[str, str],
                     headers: dict[str, str]) -> httpd.Response | httpd.SSE:
        home = join.route(path) if headers.get(":method", "GET") == "GET" else None
        # a join URL's page (ADR-028, RT-6.51 step 11): public, under the served
        # settings' rate bound; GET only, a POST there meets _route's 405
        answer = (self._join_page(home, query, headers) if home is not None
                  else await self._route(path, query, headers))
        # the console's own observation (#158): every answered request, by its
        # bucketed route, its method (the logout posts) and its status; an
        # SSE counts as the 200 its stream answers
        self.telemetry.note(telemetry.route_bucket(path, self.settings.health_path),
                            headers.get(":method", "GET"),
                            getattr(answer, "status", 200))
        return answer

    async def _route(self, path: str, query: dict[str, str],
                     headers: dict[str, str]) -> httpd.Response | httpd.SSE:
        s = self.settings
        if (headers.get(":method", "GET") == "POST") != (path in POST_PATHS):
            # the logout and the owner's "Seen" alone change state and take POST
            # only, so no cross-site link or <img> can end a session or confirm a
            # notice (RT-6.43 step 9, RT-6.34)
            return httpd.Response(status=405, body=b"method not allowed",
                                  content_type="text/plain",
                                  headers=(("Allow", "POST" if path in POST_PATHS
                                            else "GET"),))
        if path in self._own:
            # the routes with a handler of their own: the owner's "Seen" on a
            # theft notice (RT-6.34) and the served settings (RT-6.48)
            return await self._own[path](query, headers)
        if path == s.health_path:
            # readiness: the settings held at the start, and the NATS server
            # answers (a TLS handshake for tls://). There is no reader before
            # a login (RT-6.43), so no fleet to wait for: each operator's
            # connection is that session's, renewed and retried on its own.
            # The pin's state is named, never the reason's detail (RT-6.48);
            # a pin that does not verify makes the console no less ready
            if self.settings.nats_url and not await self._nats_reachable():
                return httpd.Response.text("the NATS server does not answer\n"
                                           + self._health(), 503)
            return httpd.Response.text("ok\n" + self._health())
        if path == "/livez":
            # liveness: the process serves; every reader retries on its own
            return httpd.Response.text("ok")
        if path in ("/login", "/callback"):
            if s.login_off:
                return httpd.Response.text("login off", 400)
            if self.endpoints is None:
                return httpd.Response.text("the issuer's endpoints are not"
                                           " in yet", 503)
            return await self._login(path, query, headers)
        if path == "/v1/me":
            if self._operator(headers) is None:
                return _unauthorized()
            operator = self._operator(headers)
            assert operator is not None
            view = self._view(self._session_token(headers))
            return httpd.Response.json(
                {"username": operator.username, "display_name": operator.display,
                 "groups": list(operator.groups),
                 # the session's own reading (RT-6.43): "reading", "waiting: …",
                 # "refused: …", "ended…" — the reason a fleet stays empty
                 "bus": view.bus(), "build": self.build.as_json(),
                 # how long this login may still answer an ask, and the way to a
                 # fresh one (RT-6.43 step 14): the page's hint, the route checks again
                 "login_fresh_sec": answers.login_fresh_sec(operator.auth_time),
                 "fresh_login": FRESH_LOGIN,
                 # in the operators group: today's views ("Administration" until that
                 # tab is designed, ask n1:ai-agent-bus-dev:12489); else the Homes page
                 # alone. A hint for the page; every route checks again
                 "operator": operator.operator,
                 # the Homes page (RT-6.50): on when the login service's address is set
                 "homes": bool(s.directory_api),
                 # "Add agent" (ADR-028 point 6, #799): the join URL's form for this person,
                 # with their username as ?owner= and the TXT record's name; never a
                 # fingerprint (RT-6.48 step 2)
                 "join": self._join_info(operator.username)},
                headers=API_HEADERS)
        if path == "/v1/fleet":
            return self._stream(self._session_token(headers))
        if path in ("/v1/asks", "/v1/notices", "/v1/stats", "/v1/agent-stats"):
            if refused := self._not_operator(headers):
                return refused
            # RT-6.43 steps 6 and 8, #201: read-only, from the agents' own records
            # as this session's own consumers deliver them; "for me" by the
            # operator's anchor; the per-agent rows only of own or trusted agents,
            # the aggregate reports over every agent (ADR-015 point 15)
            view = self._view(self._session_token(headers))
            span = query.get("range", stats_view.DEFAULT_RANGE)
            if path == "/v1/stats" and span not in stats_view.RANGES:
                return httpd.Response.text("range: one of " + ", ".join(stats_view.RANGES), 400)
            # the year's counting runs in a worker thread (100k lines take seconds)
            # /v1/notices: the theft notices about the operator's own anchor only (RT-6.34)
            payload = (view.asks() if path == "/v1/asks"
                       else view.notices() if path == "/v1/notices"
                       else await view.stats.reports_async(span) if path == "/v1/stats"
                       else view.agent_stats())
            return httpd.Response.json(payload, headers=API_HEADERS)
        if path in ("/v1/groups", "/v1/goals"):
            if refused := self._not_operator(headers):
                return refused
            # #283: the agents list's groups and "At a glance", counted here; #326, RT-6.43
            # step 13: the goal records of the homes this login may see, as its own goals
            # consumer delivers them: read-only, nothing computed here
            view = self._view(self._session_token(headers))
            read = {"/v1/groups": view.groups, "/v1/goals": view.goals}[path]
            return httpd.Response.json(read(query.get("by", "home"), query.get("scope", "mine")),
                                       headers=API_HEADERS)
        if path == "/v1/graph":
            if refused := self._not_operator(headers):
                return refused
            # #353: the graph beside the list, over the list's scope only; the
            # operator's own person node is marked from the login's own record
            # (RT-6.43 step 2), never from anything the browser sends
            view = self._view(self._session_token(headers))
            return httpd.Response.json(view.graph(query.get("scope", "mine")),
                                       headers=API_HEADERS)
        if path == "/metrics":
            # #158: who may scrape — the operator that is logged in, the same
            # right /v1/* needs; no anonymous scrape, no token of its own and no
            # new NATS right (the owner's go settled it the service variant).
            # The agent numbers are this session's own reading, the same data
            # /v1/stats shows it (RT-6.43); console metrics are the process's.
            # The unattended variant serves on its own listener only
            # (handle_metrics): a token-gated page has no place on the
            # operators' network, the owner's ask said loopback.
            if refused := self._not_operator(headers):
                return refused
            readers = [v.reader for v in self.sessions.views()
                       if v.reader is not None]
            return httpd.Response(status=200,
                                  body=telemetry.render(
                                      self.telemetry, self.sessions.count(),
                                      sum(self._streams.values()), readers,
                                      self._view(self._session_token(headers))).encode(),
                                  content_type="text/plain; version=0.0.4; charset=utf-8",
                                  headers=API_HEADERS)
        if path.startswith("/v1/threads/"):
            if refused := self._not_operator(headers):
                return refused
            return httpd.Response.json({"posts": [], "next": None},
                                       headers=API_HEADERS)
        if path == "/logout":
            own = urlsplit(s.public_url)
            want = f"{own.scheme}://{own.netloc}"
            origin = headers.get("origin", "")
            if origin and origin != want:
                return httpd.Response.text("cross-site logout", 403)
            # a cross-site <img> or navigation sends no Origin; Fetch
            # Metadata names the site anyway (absent: as old as the header)
            fetch_site = headers.get("sec-fetch-site", "")
            if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
                return httpd.Response.text("cross-site logout", 403)
            token = self._session_token(headers)
            # the server ends it, not only the cookie
            hint = self.sessions.drop(token) if token else ""
            # RT-6.43 step 9: then the realm's own session (RP-initiated
            # logout), so /login does not slip back in through Keycloak's
            # single sign-on; the stored ID token is the hint, expired or not;
            # with no live session (a restart) the realm asks to confirm
            if s.login_off:
                response = httpd.Response.see("/")
            else:
                target = ""
                if self.endpoints is None:
                    log.warning("console logout: the issuer's endpoints are not"
                                " in yet; the Keycloak session stays open")
                else:
                    target = auth.logout_url(self.endpoints, s.client_id,
                                             f"{self.base()}/", hint)
                    if not target:
                        log.warning("console logout: the issuer names no"
                                    " end-session endpoint; the Keycloak"
                                    " session stays open")
                # without the realm's logout, a page that starts no login:
                # /login would come straight back in through the open session
                response = (httpd.Response.see(target) if target
                            else httpd.Response.text(LOGGED_OUT_LOCALLY))
            # the hint travels in the Location URL: kept out of caches and
            # of the next page's Referer (it still reaches the browser's
            # history and the access logs of Keycloak and its proxy)
            response.headers = response.headers + (
                ("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0"),
                ("Cache-Control", "no-store"),
                ("Referrer-Policy", "no-referrer"))
            return response
        # the browser app
        operator = self._operator(headers)
        if path == "/" and operator is None:
            return httpd.Response.see("/login")
        data = self._data_of(path)
        if data is not None or path in ("/", "") or path.startswith("/assets/"):
            return self._static(path)
        return httpd.Response.text("not found", 404)

    async def _settings(self, query: dict[str, str], headers: dict[str, str]) -> httpd.Response:
        """RT-6.48: the served settings, public and from memory, under the
        endpoint's own rate bound; no CORS header, so no other site's page
        reads them in a browser."""
        if refused := self._too_many(headers):
            return refused
        return httpd.Response(status=200, body=self._served,
                              content_type="application/json", headers=API_HEADERS)

    async def _marketplace(self, query: dict[str, str], headers: dict[str, str]) -> httpd.Response:
        """Claude Code's marketplace from the verified pin, public and from
        memory, under the served settings' rate bound, no CORS header; no
        repository set: not found, as any unknown path."""
        if self._market is None:
            return httpd.Response.text("not found", 404)
        if refused := self._too_many(headers):
            return refused
        m = self._market
        return httpd.Response(status=m.status, body=m.body, content_type=m.content_type,
                              headers=API_HEADERS)

    def _join(self, home: str = "", owner: str = "") -> join.Join:
        """This console's join URL for a home and an owner hint (join.make)."""
        return join.make(self.settings.public_url, home, owner)

    def _join_commands(self, made: join.Join) -> list[str]:
        """The commands that run a join URL, from the pinned release where there is one."""
        pinned = self.pin.tag if self.pin.verified else ""
        return join.command(made, pinned, self.settings.marketplace_repo)

    def _join_info(self, username: str) -> dict[str, Any] | None:
        """What "Add agent" needs for this person (ADR-028 point 6): the join URL of the
        console's default home with ?owner=, the TXT record's name and the commands; the
        page puts a home's name in with the same form. None when the console's address
        or the username cannot make a join URL the host takes (an http console in a
        test, a username outside the login's form): the page then says so."""
        try:
            made = self._join("", username)
        except Refused:
            try:
                made = self._join()
            except Refused:
                return None
        site = self.settings.public_url.strip().rstrip("/")
        market = self._market
        return {"base": site + join.PATH,
                "owner": made.owner, "record": made.record or None,
                "url": made.url, "commands": self._join_commands(made),
                # #799: the Agents page's "Add agent" names the release this console pinned
                # and verified, and its marketplace where it serves one (null otherwise)
                "release": self.pin.tag if self.pin.verified else None,
                "marketplace_name": self.settings.marketplace_name,
                "marketplace": (site + marketplace.MARKETPLACE_PATH
                                if market is not None and market.status == 200 else None)}

    def _join_page(self, home: str, query: dict[str, str],
                   headers: dict[str, str]) -> httpd.Response:
        """`GET /join[/<home>][?owner=]` (ADR-028 point 1, RT-6.51 step 1): what a join
        URL is and the command that uses it; public, under the served settings' rate
        bound, plain HTML without a script, never a fingerprint (RT-6.48 step 2). A home
        or owner of another form than the host's parser takes is 400 with the parser's
        reason, a fixed text that never names the value (RT-6.51 step 1)."""
        if refused := self._too_many(headers):
            return refused
        try:
            made = self._join(home, query.get("owner", ""))
        except Refused as exc:
            return httpd.Response.json({"error": f"not a join URL: {exc}"}, 400, API_HEADERS)
        return httpd.Response(status=200, body=join.page(made, self._join_commands(made)),
                              content_type="text/html; charset=utf-8", headers=API_HEADERS)

    def _too_many(self, headers: dict[str, str]) -> httpd.Response | None:
        """The 429 of the served settings' rate bound, one bucket for the three
        public paths (/settings/v1, the marketplace, /join); None when the request
        may pass."""
        wait = self.bound.admit(headers.get(":peer", ""), headers.get("x-forwarded-for", ""))
        if wait:
            return httpd.Response.json({"error": "too many requests"}, 429,
                                       API_HEADERS + (("Retry-After", served.retry_after(wait)),))
        return None

    def _health(self) -> str:
        """The health answer's lines after its first: the pin's and the
        marketplace's state, never a reason's detail."""
        return self.pin.health() + "\n" + marketplace.health(self._market)

    # --- the login flow -------------------------------------------------------------------

    async def _login(self, path: str, query: dict[str, str],
                     headers: dict[str, str]) -> httpd.Response:
        assert self.endpoints is not None
        if path == "/login":
            return self._start_login(query, headers)
        return await self._callback(query, headers)

    def _start_login(self, query: dict[str, str],
                     headers: dict[str, str]) -> httpd.Response:
        """A fresh state and PKCE verifier, kept here (the verifier never
        leaves the server), and the browser's cookie for this login alone.
        ``restarted=1`` (a callback's restart) only makes the login stricter:
        its failed callback shows the page, never a second restart."""
        assert self.endpoints is not None
        now = time.time()
        while self._state_rate and now - self._state_rate[0] > STATE_RATE_SEC:
            self._state_rate.popleft()
        if len(self._state_rate) >= STATE_RATE_MAX:
            # a flood gets a 429, never the power to evict a genuine
            # login state by filling the table (RISK-24)
            return httpd.Response.text("too many logins; wait a minute", 429)
        self._state_rate.append(now)
        # fresh=1: the realm asks for the password again, for an answer that needs a
        # login of at most 10 minutes (RT-6.43 step 14)
        url, state, verifier = auth.login_url(self.endpoints, self.settings.client_id,
                                              f"{self.base()}/callback",
                                              fresh=query.get("fresh") == "1")
        browser, labels = self._flow_list(headers)
        browser = browser or secrets.token_urlsafe(16)
        held = [x for x in labels if x != state[:8]] + [state[:8]]
        dropped, held = held[:-FLOWS_PER_BROWSER], held[-FLOWS_PER_BROWSER:]
        self._make_room(now, browser)
        login = _Login(verifier, now + STATE_TTL, _b64u_cookie(), browser,
                       query.get("restarted") == "1", auth.return_path(query.get("back")))
        self._pending[state] = login
        response = httpd.Response.see(url)
        response.headers = response.headers + (
            ("Set-Cookie", self._cookie(FLOW_PREFIX + state[:8], login.flow,
                                        int(STATE_TTL), "/callback")),
            *(("Set-Cookie", self._cookie(FLOW_PREFIX + label, "", 0, "/callback"))
              for label in dropped),
            ("Set-Cookie", self._cookie(FLOW_LIST, ".".join([browser, *held]),
                                        int(STATE_TTL))),)
        return response

    def _make_room(self, now: float, browser: str) -> None:
        """Expired states go; this browser keeps at most FLOWS_PER_BROWSER - 1
        beside the new one, found by its own random id in the server's rows
        (never by a label the client names); the whole table at most
        STATE_MAX - 1, the oldest first."""
        self._pending = {k: row for k, row in self._pending.items() if row.until > now}
        mine = sorted((k for k, row in self._pending.items() if row.browser == browser),
                      key=lambda k: self._pending[k].until)
        for key in mine[:max(0, len(mine) + 1 - FLOWS_PER_BROWSER)]:
            del self._pending[key]
        while len(self._pending) >= STATE_MAX:
            oldest = min(self._pending, key=lambda k: self._pending[k].until)
            del self._pending[oldest]

    def _flow_list(self, headers: dict[str, str]) -> tuple[str | None, list[str]]:
        """FLOW_LIST: the browser's random id, then the labels of its open
        logins, oldest first; anything else in it is dropped."""
        browser, *rest = (self._cookie_value(headers, FLOW_LIST) or "").split(".")
        labels: list[str] = []
        for label in rest[-2 * FLOWS_PER_BROWSER:]:
            if _LABEL.fullmatch(label) and label not in labels:
                labels.append(label)
        return (browser if _BROWSER.fullmatch(browser) else None), labels

    def _flow_done(self, headers: dict[str, str], label: str | None
                   ) -> tuple[tuple[str, str], ...]:
        """The callback ends its own login in the browser, on success and on
        failure alike: its cookie expires and its label leaves the list."""
        if label is None:
            return ()
        browser, labels = self._flow_list(headers)
        held = [x for x in labels if x != label]
        listed = (self._cookie(FLOW_LIST, ".".join([browser, *held]), int(STATE_TTL))
                  if browser and held else self._cookie(FLOW_LIST, "", 0))
        return (("Set-Cookie", self._cookie(FLOW_PREFIX + label, "", 0, "/callback")),
                ("Set-Cookie", listed))

    def _guard(self, on: bool) -> tuple[str, str]:
        return ("Set-Cookie", self._cookie(GUARD_COOKIE, "1" if on else "",
                                           GUARD_SEC if on else 0, "/callback"))

    async def _callback(self, query: dict[str, str],
                        headers: dict[str, str]) -> httpd.Response:
        """Keycloak's answer (RT-6.43 step 1). The state is single-use, gone at
        this first read. What a fresh login fixes (an unknown or expired state,
        a missing or foreign flow cookie, no code) restarts the login once;
        what it cannot fix shows the error page. Never logs the code, the
        state, the verifier or a token."""
        state = query.get("state", "")
        label = state[:8] if _LABEL.fullmatch(state[:8]) else None
        row = self._pending.pop(state, None)
        done = self._flow_done(headers, label)
        if "error" in query:
            word = query["error"] if _ERROR_WORD.fullmatch(query["error"]) else "an unknown error"
            log.warning("console login: Keycloak answered %s", word)
            return self._error_page(400, f"Keycloak did not complete the login ({word}).", done)
        got = self._cookie_value(headers, FLOW_PREFIX + label) if label else None
        if row is None or row.until < time.time():
            reason = "an unknown or expired login state"
        elif not query.get("code"):
            reason = "a callback without a code"
        elif not got or not hmac.compare_digest(got.encode(), row.flow.encode()):
            # a login of ours has its flow cookie; without it, it is not this
            # browser's: a fresh login of its own person, never this code
            reason = "no matching flow cookie"
        else:
            return await self._finish(query["code"], row.verifier, headers, done, row.back)
        return self._restart(reason, row, headers, done)

    def _restart(self, reason: str, row: _Login | None, headers: dict[str, str],
                 done: tuple[tuple[str, str], ...]) -> httpd.Response:
        """Once per login started: a fresh /login (new state, new verifier),
        never the old code. The control is the server's own mark: the restart
        starts a login marked restarted, whose failed callback shows the page,
        so even a browser without cookies restarts once. The guard cookie
        covers what the server cannot see, a state it no longer holds."""
        if (row is not None and row.restarted) or self._cookie_value(headers, GUARD_COOKIE):
            log.warning("console login: %s, again after a restart: the error page", reason)
            return self._error_page(400, "The login could not be completed.", done)
        log.warning("console login: %s: starting the login once more", reason)
        # #793: the restart keeps where the login started from, while the server still holds it
        back = auth.return_path(row.back if row is not None else None)
        response = httpd.Response.see("/login?restarted=1" + (f"&back={quote(back, safe='')}" if back != "/" else ""))
        response.headers = response.headers + (*done, self._guard(True))
        return response

    def _error_page(self, status: int, what: str,
                    done: tuple[tuple[str, str], ...]) -> httpd.Response:
        """Plain HTML, no script: what happened and a link to a fresh login."""
        body = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                "<title>Console login</title></head><body>"
                "<h1>The login did not complete</h1>"
                f"<p>{html.escape(what)}</p>"
                "<p><a href=\"/login\">Sign in again</a></p></body></html>")
        return httpd.Response(status=status, body=body.encode(),
                              content_type="text/html; charset=utf-8",
                              headers=API_HEADERS + (*done, self._guard(False)))

    async def _finish(self, code: str, verifier: str, headers: dict[str, str],
                      done: tuple[tuple[str, str], ...], back: str = "/") -> httpd.Response:
        """The code for tokens, the tokens for an operator, the operator for a
        session. None of these failures restarts: a fresh login would not fix
        them, or (a refused code) would only loop."""
        assert self.endpoints is not None
        s = self.settings
        try:
            tokens = await auth.exchange(self.endpoints, s.client_id,
                                         f"{self.base()}/callback", code, verifier)
        except auth.Refused as exc:
            # a stale or used code: nothing about the person
            log.warning("console login: the code was refused: %s", exc)
            return self._error_page(400, "The login expired or was already used.", done)
        except (auth.AuthError, httpx.HTTPError, OSError, TimeoutError) as exc:
            return self._fault(exc, done)
        try:
            operator = await auth.verify(s, self.endpoints, self.keyring, tokens.access)
        except auth.Refused as exc:
            # the token itself (issuer, client, expiry, no username or sub): no group
            # refuses anyone any more (ask n1:ai-agent-bus-dev:12489)
            log.warning("console login refused: %s", exc)
            return self._error_page(403, "The console could not accept this login's token."
                                    " Ask the console's operator to check its Keycloak"
                                    " client, then sign in again.", done)
        except (auth.AuthError, httpx.HTTPError, OSError, TimeoutError) as exc:
            return self._fault(exc, done)
        presented = self._session_token(headers)
        if presented:
            # a login from a browser that still holds a session ends that one
            self.sessions.drop(presented)
        token = self._open_session(operator, tokens)
        # #793: back to the page and the ask the login started from, a path of the web app only,
        # kept with the state at /login and checked again here, never read from this callback
        response = httpd.Response.see(auth.return_path(back))
        response.headers = response.headers + (
            ("Set-Cookie", self._cookie(COOKIE, token, int(s.session_sec))),
            *done, self._guard(False))
        log.info("console login: %s", operator.username)
        if operator.auth_time <= 0:
            # Without it no login is ever fresh, and the person would loop through the
            # password prompt on every answer (RT-6.43 step 14, console/server/README.md).
            log.warning("console login: %s: the access token carries no auth_time, so this person"
                        " cannot answer asks from the console; give the console's client the"
                        " realm's \"basic\" client scope", operator.username)
        return response

    def _fault(self, exc: Exception, done: tuple[tuple[str, str], ...]
               ) -> httpd.Response:
        # discovery, token endpoint, jwks, transport: the server's fault,
        # not the person's
        log.warning("console login failed: %s: %s", type(exc).__name__, exc)
        return self._error_page(502, "The console could not reach the login server."
                                " Try again in a moment.", done)


    # --- the operator's own connection (RT-6.43) ---------------------------------------

    def _open_session(self, operator: auth.Operator, tokens: auth.Tokens) -> str:
        """A session with a view of its own and the login's tokens held once
        (``auth.Keys``: the reader's renewals and the calls to the login service
        as the person, RT-6.50); for an operator, with NATS set, a reader that
        connects as this person with a key pair made for this login. A person
        outside the operators group gets no reader: the login service issues
        no NATS credential on the console's path without the group (RT-6.43)."""
        s = self.settings
        view = View(s.presence_subject, s.stats_subject,
                    count=self.telemetry.note_event)
        sub, in_group = operator.sub, operator.operator

        async def renew(refresh: str) -> auth.Tokens:
            return await self._renew(sub, refresh, in_group)

        view.keys = auth.Keys(tokens, renew)
        if s.nats_url and in_group:
            view.reader = PersonReader(s, tokens, view.keys.refresh, view,
                                       until=time.time() + s.session_sec,
                                       on_end=lambda: self.sessions.end(view))
        token = self.sessions.issue(operator, s.session_sec, view,
                                    per_person=SESSIONS_PER_OPERATOR,
                                    id_token=tokens.id_token)
        if view.reader is not None:
            view.reader.start()
        return token

    async def _renew(self, sub: str, refresh: str, in_group: bool = True) -> auth.Tokens:
        """Fresh tokens for a login's renewal, verified as at the login: the
        realm's refusal, a token of another ``sub`` or, for a session that
        logged in as an operator, a token no longer in the operators' group is
        ``auth.Refused`` and ends the session (RT-6.43 step 4)."""
        if self.endpoints is None:
            raise auth.AuthError("the issuer's endpoints are not in")
        tokens = await auth.refresh(self.endpoints, self.settings.client_id, refresh)
        operator = await auth.verify(self.settings, self.endpoints, self.keyring,
                                     tokens.access)
        if operator.sub != sub:
            raise auth.Refused("the refreshed token names another person")
        if in_group and not operator.operator:
            raise auth.Refused("the refreshed token is no longer in the operators group")
        return tokens

    async def _nats_reachable(self) -> bool:
        now = time.monotonic()
        if self._reach is None or now - self._reach[0] > REACH_CACHE_SEC:
            self._reach = (now, await reachable(self.settings))
        return self._reach[1]


_LABEL = re.compile(r"[A-Za-z0-9_-]{8}")      # a state's first 8 characters
_BROWSER = re.compile(r"[A-Za-z0-9_-]{22}")   # FLOW_LIST's random browser id


class _Login(NamedTuple):
    """A login started at /login and not yet called back (#526)."""
    verifier: str      # PKCE: never leaves the server
    until: float
    flow: str          # the flow cookie's value, compared whole
    browser: str       # FLOW_LIST's random id: the browser's own logins
    restarted: bool    # started by a restart: its failure shows the page
    back: str = "/"    # the web app's address to return to (#793, auth.return_path)
_ERROR_WORD = re.compile(r"[a-z_]{1,40}")     # Keycloak's error=, else not logged


def _b64u_cookie() -> str:
    import base64
    return base64.urlsafe_b64encode(secrets.token_bytes(24)).rstrip(b"=").decode()


def _unauthorized() -> httpd.Response:
    return httpd.Response.json({"error": "login required"}, 401,
                               API_HEADERS)


def _not_in_group() -> httpd.Response:
    """A logged-in person outside the operators group on one of today's views."""
    return httpd.Response.json({"error": "the operators group's view"}, 403, API_HEADERS)


async def serve(settings: config.Settings) -> None:
    console = Console(settings)
    logging.basicConfig(level=logging.INFO)
    askcards.warn_prefix(os.environ)
    await console.start()
    log.info("console: http://%s:%d %s", settings.listen_host,
             console._http.bound_port if console._http else settings.listen_port,
             f"(web: {settings.web_dir or 'off'})")
    try:
        await asyncio.Event().wait()
    finally:
        await console.stop()
