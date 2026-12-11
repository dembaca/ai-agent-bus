"""The Homes page's calls (RT-6.50, ADR-023 points 2, 3 and 8): the console calls the login
service's routes for a person's own homes as that person, with the access token of their
own login (``auth.Keys``), and nothing else.

- **A fixed table, never a path passed on.** The browser names an act and a home; the
  console builds the login service's path itself from ``ACTS`` and the home's name, which
  follows the directory's channel rule. No act reaches ``/v1/admin`` or any route an
  administrator's token takes: the login service answers a console token there with 403
  anyway (RT-6.50 step 1), and the table never asks.
- **The login service decides.** Who may do what, the bus's own login rule included (a
  console token outside it gets 403 on every route), is the login service's word; the
  console passes its status and its JSON answer on, bounded in size; its 401 (the
  console's token refused there) and a 5xx become 502, so a browser is never sent to log
  in again on the login service's word.
- **A members change** reads the home's revision first and sends the change over it
  (RT-6.40 step 5's If-Match): the change is a list of names added and removed, so the
  revision guards only against a home that changed in between, which then answers 409.
"""
from __future__ import annotations

import json
import re
import unicodedata
import ssl
from collections.abc import Callable
from datetime import date
from dataclasses import dataclass
from typing import Any

import httpx

from . import config

REQUEST_MAX = 4096         # an act's JSON from the browser
ANSWER_MAX = 1 << 20       # the login service's answer: a person's homes and their people
TIMEOUT_SEC = 10.0
NAMES_MAX = 64             # names in one members change
# the directory's channel rule (directory.channelRE), the host's HOME_RE
HOME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# a chat username as the members route and a handover take it (directory.UsernameRE,
# compared after lowercasing by the login service)
USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PRODUCT_RE = re.compile(r"[a-z]{1,16}")


@dataclass(frozen=True)
class Act:
    method: str
    path: str               # with {home}
    fields: frozenset[str]  # the body's fields, all optional unless named in `needs`
    needs: frozenset[str] = frozenset()


ACTS: dict[str, Act] = {
    "create": Act("POST", "/v1/homes", frozenset({"name", "bridges", "purpose"}), frozenset({"name"})),
    "bridges": Act("PUT", "/v1/homes/{home}/bridges", frozenset({"bridges"}), frozenset({"bridges"})),
    "halt": Act("POST", "/v1/homes/{home}/halt", frozenset({"why"})),
    "lift": Act("DELETE", "/v1/homes/{home}/halt", frozenset()),
    "retire": Act("POST", "/v1/homes/{home}/retire", frozenset()),
    "handover": Act("POST", "/v1/homes/{home}/handover", frozenset({"to"}), frozenset({"to"})),
    "withdraw": Act("DELETE", "/v1/homes/{home}/handover", frozenset()),
    "accept": Act("POST", "/v1/homes/{home}/accept", frozenset()),
    "decline": Act("DELETE", "/v1/homes/{home}/offer", frozenset()),
    "agents": Act("PUT", "/v1/homes/{home}/agents", frozenset({"ask_mode", "mandate", "debug"})),
    "purpose": Act("PUT", "/v1/homes/{home}/purpose", frozenset({"purpose"}), frozenset({"purpose"})),
    "members": Act("PATCH", "/v1/directory/channels/{home}/members",
                   frozenset({"add_names", "remove_names"})),
}


class BadAct(ValueError):
    """The browser's request is not one the table takes: 400 with why."""


@dataclass(frozen=True)
class Request:
    act: str
    home: str
    body: dict[str, Any] | None   # None: the route takes no body


def decode(raw: bytes) -> Request:
    """The browser's ``{"act", "home", ...fields}``, checked against ``ACTS``: a known act,
    the home by the channel rule (none for ``create``, whose ``name`` is the home), only
    the act's fields, each of its form."""
    doc = _object(raw)
    act_name = doc.pop("act", None)
    act = ACTS.get(act_name) if isinstance(act_name, str) else None
    if act is None or not isinstance(act_name, str):
        raise BadAct("act: one of " + ", ".join(ACTS))
    home = _home(act_name, doc)
    if extra := set(doc) - act.fields:
        raise BadAct(f"{act_name} takes no {', '.join(sorted(extra))}")
    if missing := act.needs - set(doc):
        raise BadAct(f"{act_name} needs {', '.join(sorted(missing))}")
    for key, value in doc.items():
        if not FIELDS[key](value):
            raise BadAct(WHY[key])
    if act_name == "members" and not (doc.get("add_names") or doc.get("remove_names")):
        raise BadAct("members: add_names or remove_names")
    if act_name == "agents" and not doc:
        raise BadAct("agents: ask_mode, mandate or debug")
    return Request(act_name, home, doc if act.fields else None)


def _object(raw: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadAct("not JSON") from None
    if not isinstance(doc, dict):
        raise BadAct("not a JSON object")
    return doc


def _home(act_name: str, doc: dict[str, Any]) -> str:
    """The home the act names: ``home``, or ``name`` for ``create``."""
    home = doc.pop("home", "")
    if act_name == "create":
        if home:
            raise BadAct("create: the home's name goes in name")
        home = doc.get("name", "")
    if not isinstance(home, str) or not HOME_RE.fullmatch(home):
        raise BadAct("home: lower-case letters, digits, hyphen and underscore, at most 64")
    return home


def _strings(value: Any, most: int, form: re.Pattern[str]) -> bool:
    return isinstance(value, list) and len(value) <= most and all(
        isinstance(v, str) and form.fullmatch(v) for v in value)


def _why(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 200 and value.isprintable()


def _purpose(value: Any) -> bool:
    """The login service's rule (`directory.ValidPurpose`), as the page's: at most 200
    characters, no control character (Unicode category Cc), so one line."""
    return isinstance(value, str) and len(value) <= 200 and not any(
        unicodedata.category(c) == "Cc" for c in value)


DEBUG_CATEGORIES = frozenset({"wake", "identity", "sig", "asks", "calls", "props", "crown"})
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _only(value: Any, allowed: frozenset[str]) -> bool:
    return isinstance(value, dict) and set(value) <= allowed


def _mandate(value: Any) -> bool:
    """None (ends it), or ``{"home", "until"?, "note"?}``."""
    if value is None:
        return True
    if not _only(value, frozenset({"home", "until", "note"})):
        return False
    home = value.get("home")
    if not isinstance(home, str) or not HOME_RE.fullmatch(home):
        return False
    return _until(value.get("until", "")) and _why(value.get("note", ""))


def _until(value: Any) -> bool:
    """"" or a real date as YYYY-MM-DD."""
    if value == "":
        return True
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _debug(value: Any) -> bool:
    """None (switches it off), or ``{"categories", "for_sec"?}``."""
    if value is None:
        return True
    if not _only(value, frozenset({"categories", "for_sec"})):
        return False
    cats = value.get("categories")
    if not (isinstance(cats, list) and cats and len(set(map(str, cats))) == len(cats)
            and all(isinstance(c, str) and c in DEBUG_CATEGORIES for c in cats)):
        return False
    secs = value.get("for_sec", 3600)
    return isinstance(secs, int) and not isinstance(secs, bool) and 60 <= secs <= 86400


# each field's check; `name` was checked as the home
FIELDS: dict[str, Callable[[Any], bool]] = {
    "name": lambda _v: True,
    "why": _why,
    "purpose": _purpose,
    "to": lambda v: isinstance(v, str) and USER_RE.fullmatch(v) is not None,
    "bridges": lambda v: _strings(v, 8, PRODUCT_RE),
    "add_names": lambda v: _strings(v, NAMES_MAX, USER_RE),
    "remove_names": lambda v: _strings(v, NAMES_MAX, USER_RE),
    "ask_mode": lambda v: v in ("direct", "coordinator", ""),
    "mandate": _mandate,
    "debug": _debug,
}
WHY = {"name": "", "why": "why: at most 200 printable characters", "to": "to: a chat username",
       "purpose": "purpose: at most 200 characters, no control character",
       "bridges": "bridges: a list of products",
       "ask_mode": 'ask_mode: "direct", "coordinator" or "" (clears it)',
       "mandate": "mandate: null, or a home, an optional until (YYYY-MM-DD) and a note of at most"
                  " 200 printable characters",
       "debug": "debug: null, or categories (distinct, of wake, identity, sig, asks, calls, props,"
                " crown) and an optional for_sec of 60 to 86400",
       "add_names": f"add_names: a list of chat usernames, at most {NAMES_MAX}",
       "remove_names": f"remove_names: a list of chat usernames, at most {NAMES_MAX}"}


@dataclass(frozen=True)
class Answer:
    status: int
    doc: Any


class Unreachable(Exception):
    """The login service did not answer, or answered out of bounds: 502."""


class Directory:
    """The login service's person routes, called with a person's access token."""

    def __init__(self, settings: config.Settings,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base = settings.directory_api.rstrip("/")
        verify: ssl.SSLContext | bool = True
        if settings.directory_ca_file:
            verify = ssl.create_default_context(cafile=settings.directory_ca_file)
        self._client: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(
            timeout=TIMEOUT_SEC, follow_redirects=False, verify=verify, transport=transport,
            trust_env=False)

    async def _call(self, client: httpx.AsyncClient, method: str, path: str, token: str,
                    body: dict[str, Any] | None = None,
                    if_match: str = "") -> tuple[Answer, str]:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if if_match:
            headers["If-Match"] = if_match
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(body).encode()
        try:
            async with client.stream(method, self.base + path, headers=headers,
                                     content=content) as res:
                raw = bytearray()
                async for chunk in res.aiter_bytes():
                    raw += chunk
                    if len(raw) > ANSWER_MAX:
                        raise Unreachable("the login service's answer is too big")
        except httpx.HTTPError as exc:
            raise Unreachable(type(exc).__name__) from None
        if res.status_code >= 500 or res.status_code == 401:
            # a 401 from the login service is its refusal of the console's own token
            # (its client not configured there, another issuer, a clock skew): never
            # the browser's 401, which sends it to log in again and in a loop through
            # Keycloak's single sign-on (the cross-review)
            raise Unreachable(f"the login service answered {res.status_code}")
        try:
            doc = json.loads(raw) if raw else {}
        except ValueError:
            raise Unreachable("the login service's answer is no JSON") from None
        return Answer(res.status_code, doc), res.headers.get("etag", "")

    async def list(self, token: str) -> Answer:
        """``GET /v1/homes``: the person's own homes, those offered to them, their names."""
        async with self._client() as client:
            answer, _etag = await self._call(client, "GET", "/v1/homes", token)
            return answer

    async def act(self, token: str, req: Request) -> Answer:
        """One act of ``ACTS`` as the person; a members change over the home's revision."""
        act = ACTS[req.act]
        path = act.path.format(home=req.home)
        async with self._client() as client:
            if req.act != "members":
                answer, _etag = await self._call(client, act.method, path, token, req.body)
                return answer
            read, etag = await self._call(client, "GET", f"/v1/directory/channels/{req.home}",
                                          token)
            if read.status != 200 or not etag:
                return read
            answer, _etag = await self._call(client, act.method, path, token, req.body, etag)
            return answer
