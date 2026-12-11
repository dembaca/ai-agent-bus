"""A person's login to the console (ADR-015 point 4): OpenID Connect,
authorization code with PKCE, a Keycloak client of the console's own — and,
unlike the mcp host's login (``login.py``), the console **verifies the
token's signature** against the realm's JWKS before it believes it (RISK-12).
Every person with a token of the console's client gets in (the owner's
decision, ask n1:ai-agent-bus-dev:12489): the pages for their own homes, whose
calls the login service checks against the bus's own login rule (RT-6.50 step
1). Today's views, which read the bus, stay with the configured operators
group (``Operator.operator``); "Administration" means them until that tab is
designed.

Verifier rules as the login service's Go one (``services/auth/internal/
token``): exact issuer, audience and azp (the client's own), a required
exp with 30 s leeway, an alg allowlist (asymmetric only), a kid that
names a JWKS key, and the group claim checked against the configured
group read into ``Operator.operator``. Verification is RS256 (the realm's
ordinary keys).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import config

# the seams the tests drive: same bounds, runnable signatures
Fetch = Callable[[str], Awaitable[bytes]]
Post = Callable[[str, dict[str, str]], Awaitable[bytes]]

LEEWAY_SEC = 30.0
MAX_DOC = 1 << 19  # the discovery document, bounded (Go: 512 KiB-ish)
MAX_JWKS = 1 << 20  # the keys, bounded (Go: 1 MiB)
KEY_TTL_SEC = 3600.0
UNKNOWN_KID_RETRY_SEC = 60.0


class AuthError(Exception):
    """The path broke: discovery, token endpoint, jwks — 502 in the app."""


class Refused(AuthError):
    """A working path refused this login — 403, not a server fault."""


@dataclass(frozen=True)
class Operator:
    username: str
    display: str
    groups: tuple[str, ...]
    # the token's `sub`: who the person is (a username may pass to someone
    # else); a renewal must name the same one
    sub: str = ""
    # when the person last signed in at Keycloak (the token's `auth_time`, Unix
    # seconds; 0 when it names none): an answer needs it at most 10 minutes old
    # (RT-6.43 step 14); the session keeps the login's, a refresh changes nothing
    auth_time: float = 0.0
    # in the operators group (CB_CONSOLE_OPERATOR_GROUP): today's views, their
    # reads and the person's NATS reader (RT-6.43); everyone else gets the
    # pages for their own homes only
    operator: bool = False


@dataclass
class Endpoints:
    issuer: str
    authorization: str
    token: str
    jwks: str
    discovered_at: float = 0.0
    # RP-initiated logout (RT-6.43 step 9); "" when the realm names none
    end_session: str = ""


async def _get(url: str, limit: int, fetch: Fetch | None) -> bytes:
    if fetch is not None:  # a test seam with the same bounds
        body = await fetch(url)
        if len(body) > limit:
            raise AuthError("answer too big")
        return body
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        res = await client.get(url)
        if res.status_code != 200 or len(res.content) > limit:
            raise AuthError(f"{url}: no answer or too big")
        return res.content


async def discover(issuer: str, fetch: Fetch | None = None) -> Endpoints:
    """The issuer's own endpoints, checked: https (or http on loopback for
    a test), each answered by the issuer's own site."""
    body = await _get(f"{issuer.rstrip('/')}/.well-known/openid-configuration",
                      MAX_DOC, fetch)
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise AuthError(f"openid configuration unreadable: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("issuer") != issuer:
        raise AuthError("the issuer answers as another issuer")
    out = Endpoints(issuer=issuer,
                    authorization=_same(issuer, doc.get("authorization_endpoint")),
                    token=_same(issuer, doc.get("token_endpoint")),
                    jwks=_same(issuer, doc.get("jwks_uri")),
                    end_session=(_same(issuer, doc["end_session_endpoint"])
                                 if doc.get("end_session_endpoint") is not None
                                 else ""))
    out.discovered_at = time.monotonic()
    return out


def _same(issuer: str, value: object) -> str:
    if not isinstance(value, str):
        raise AuthError("no endpoint")
    split = urlsplit(value)
    root = urlsplit(issuer)
    if split.scheme not in ("https", "http") or not split.hostname:
        raise AuthError(f"endpoint {value!r} is not an http(s) URL")
    if split.scheme == "http" and split.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise AuthError(f"endpoint {value!r} is plain http off loopback")
    if (split.scheme, split.hostname, split.port) != (root.scheme, root.hostname, root.port):
        raise AuthError(f"endpoint {value!r} is another site than the issuer")
    return value


@dataclass
class Keyring:
    """The realm's JWKS keys, by kid: fetched with bounds (10 s, 1 MiB,
    no redirects), cached for an hour, fetched again on an unknown kid —
    at most once a minute."""
    _keys: dict[str, dict[str, Any]] = field(default_factory=dict)
    _fetched_at: float = 0.0

    async def public_key(self, jwks_url: str, kid: str,
                      fetch: Fetch | None = None) -> dict[str, Any]:
        if self._fetched_at == 0.0 or (kid not in self._keys
                                       and self._fetched_at < time.monotonic() - UNKNOWN_KID_RETRY_SEC) \
                or time.monotonic() - self._fetched_at > KEY_TTL_SEC:
            await self._load(jwks_url, fetch)
        if kid not in self._keys:
            raise AuthError(f"no jwt key {kid!r} at the issuer")
        return self._keys[kid]

    async def _load(self, jwks_url: str, fetch: Fetch | None) -> None:
        body = await _get(jwks_url, MAX_JWKS, fetch)
        try:
            doc = json.loads(body)
            keys = doc["keys"] if isinstance(doc, dict) else None
            if not isinstance(keys, list) or len(keys) > 32:
                raise AuthError("jwks: not a small list of keys")
            self._keys = {k["kid"]: k for k in keys
                          if isinstance(k, dict) and isinstance(k.get("kid"), str)}
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthError(f"jwks unreadable: {exc}") from exc
        self._fetched_at = time.monotonic()


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64u(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def login_url(endpoints: Endpoints, client_id: str, redirect_uri: str,
              scopes: str = "openid", fresh: bool = False) -> tuple[str, str, str]:
    """The authorization URL for a session, with PKCE S256: returns
    (url, state, code_verifier) — the verifier never leaves the server.
    ``fresh``: the realm asks for the password again even with its single
    sign-on open (``prompt=login``, ``max_age=0``), so the token's
    ``auth_time`` is now: an answer needs a login of at most 10 minutes
    (RT-6.43 step 14)."""
    from urllib.parse import quote
    verifier = _b64u(secrets.token_bytes(48))
    challenge = _b64u(hashlib.sha256(verifier.encode()).digest())
    state = _b64u(secrets.token_bytes(24))
    sep = "&" if "?" in endpoints.authorization else "?"
    url = (f"{endpoints.authorization}{sep}response_type=code"
           f"&client_id={quote(client_id, safe='')}"
           f"&redirect_uri={quote(redirect_uri, safe='')}"
           f"&scope={quote(scopes, safe='')}&state={state}"
           f"&code_challenge={challenge}&code_challenge_method=S256")
    if fresh:
        url += "&prompt=login&max_age=0"
    return url, state, verifier


def logout_url(endpoints: Endpoints, client_id: str, post_logout_redirect_uri: str,
               id_token: str = "") -> str:
    """The realm's end-session URL for an RP-initiated logout (RT-6.43
    step 9): ``client_id`` and ``post_logout_redirect_uri`` always, the
    login's stored ID token as ``id_token_hint`` whenever there is one,
    expired or not (OpenID Connect allows it; Keycloak checks the hint's
    signature, not its expiry) — without one, as after a restart, the realm
    asks the person to confirm the logout. "" when the realm names no
    end-session endpoint."""
    from urllib.parse import quote
    if not endpoints.end_session:
        return ""
    sep = "&" if "?" in endpoints.end_session else "?"
    url = (f"{endpoints.end_session}{sep}client_id={quote(client_id, safe='')}"
           f"&post_logout_redirect_uri={quote(post_logout_redirect_uri, safe='')}")
    if id_token:
        url += f"&id_token_hint={quote(id_token, safe='')}"
    return url


@dataclass(repr=False)
class Tokens:
    """A login's Keycloak tokens, in memory only and never printed: the
    access token (the NATS connect token, RT-6.43) and the refresh token
    of the ordinary session (no ``offline_access``), empty if none came;
    the ID token, kept only as the logout's hint (RT-6.43 step 9)."""
    access: str
    refresh: str = ""
    id_token: str = ""

    def __repr__(self) -> str:
        return "Tokens(…)"


KEYS_MARGIN_SEC = 30.0   # an access token this close to its exp is renewed before a call


class Keys:
    """One session's tokens, held once (RT-6.43 step 4, RT-6.50): the reader's
    renewals and the calls to the login service as the person take them from
    here, so the realm sees one refresh chain per login, never two that
    rotate each other's refresh token away. Each renewal goes through
    ``renew`` (verified, the same ``sub``); a refusal there ends the tokens.
    ``drop`` at the session's end: nothing is kept."""

    def __init__(self, tokens: Tokens, renew: Callable[[str], Awaitable[Tokens]]) -> None:
        self._tokens: Tokens | None = tokens
        self._renew = renew
        self._lock = asyncio.Lock()

    async def refresh(self, _stale: str = "", seen: str = "") -> Tokens:
        """Fresh tokens from the newest refresh token, whatever the caller held
        (the reader's ``Renew`` signature); ``Refused`` once dropped or refused.
        ``seen``: the access token the caller found due; when another call renewed
        it meanwhile, that renewal's tokens serve (no second refresh in a row)."""
        async with self._lock:
            if self._tokens is None:
                raise Refused("the session ended")
            if seen and self._tokens.access != seen:
                return self._tokens
            try:
                self._tokens = await self._renew(self._tokens.refresh)
            except Refused:
                self._tokens = None
                raise
            return self._tokens

    async def access(self) -> str:
        """An access token with at least KEYS_MARGIN_SEC left, renewed first when
        it has less; ``Refused`` once the session's tokens are gone."""
        tokens = self._tokens
        if tokens is None:
            raise Refused("the session ended")
        if _expires(tokens.access) - time.time() < KEYS_MARGIN_SEC:
            tokens = await self.refresh(seen=tokens.access)
        return tokens.access

    def drop(self) -> None:
        self._tokens = None


def _expires(raw: str) -> float:
    """A verified access token's ``exp`` (0 when unreadable: renew it)."""
    try:
        payload = json.loads(_unb64u(raw.split(".")[1]))
        exp = payload.get("exp") if isinstance(payload, dict) else None
    except (ValueError, IndexError):
        return 0.0
    return float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else 0.0


async def _token_call(endpoints: Endpoints, form: dict[str, str],
                      post: Post | None, what: str) -> Tokens:
    if post is not None:  # as _get: a test seam
        body = await post(endpoints.token, form)
        doc = json.loads(body)
    else:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            res = await client.post(endpoints.token, data=form)
            if res.status_code in (400, 401):
                # the realm said no (invalid_grant: the session ended, or the
                # client's grant is off): a refusal. 408, 429 and 5xx pass
                raise Refused(f"token endpoint refused the {what}")
            if res.status_code != 200 or len(res.content) > MAX_DOC:
                raise AuthError(f"token endpoint failed on the {what}")
            doc = res.json()
    if not isinstance(doc, dict) or not isinstance(doc.get("access_token"), str):
        raise AuthError("no access token in the answer")
    refresh = doc.get("refresh_token")
    id_token = doc.get("id_token")
    return Tokens(access=doc["access_token"],
                  refresh=refresh if isinstance(refresh, str) else "",
                  id_token=id_token if isinstance(id_token, str) else "")


async def exchange(endpoints: Endpoints, client_id: str, redirect_uri: str,
                   code: str, verifier: str,
                   post: Post | None = None) -> Tokens:
    """The code for the login's tokens (unverified here: ``verify`` decides
    who the operator is)."""
    form = {"grant_type": "authorization_code", "code": code,
            "redirect_uri": redirect_uri, "client_id": client_id,
            "code_verifier": verifier}
    return await _token_call(endpoints, form, post, "code")


async def refresh(endpoints: Endpoints, client_id: str, refresh_token: str,
                  post: Post | None = None) -> Tokens:
    """Fresh tokens from the refresh token of the operator's ordinary
    Keycloak session (RT-6.43 step 4); a rotated refresh token replaces the
    old one, an answer without one keeps it. ``Refused`` when the realm
    refuses (the session ended or was revoked)."""
    if not refresh_token:
        raise Refused("no refresh token: the realm gave none at the login")
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": client_id}
    tokens = await _token_call(endpoints, form, post, "refresh")
    if not tokens.refresh:
        tokens.refresh = refresh_token
    return tokens


async def verify(settings: config.Settings, endpoints: Endpoints,
                 keyring: Keyring, raw: str,
                 fetch: Fetch | None = None) -> Operator:
    """One access token to an Operator: the signature verified against the
    realm's keys, and the claims checked as the login service checks them —
    the console's own client, a username and a ``sub``; the operators group
    only marks the operator, it refuses nobody."""
    try:
        head_raw, payload_raw, signature_raw = raw.split(".")
        head = json.loads(_unb64u(head_raw))
        payload = json.loads(_unb64u(payload_raw))
        signature = _unb64u(signature_raw)
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError(f"token unreadable: {exc}") from exc
    if not isinstance(head, dict) or not isinstance(payload, dict):
        raise AuthError("token not a jwt object")
    alg = head.get("alg")
    if not isinstance(alg, str) or alg not in settings.token_algs:
        raise AuthError(f"token alg {alg!r} not in the allowlist")
    kid = head.get("kid")
    if not isinstance(kid, str) or not kid:
        raise AuthError("token without a kid")
    jwk = await keyring.public_key(endpoints.jwks, kid, fetch)
    _check_signature(alg, jwk, signature, f"{head_raw}.{payload_raw}".encode())
    return _check_claims(settings, endpoints, payload)


def _check_signature(alg: str, jwk: dict[str, Any],
                      signature: bytes, signed: bytes) -> None:
    import cryptography.exceptions
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if jwk.get("kty") != "RSA" or not isinstance(jwk.get("n"), str) or not isinstance(jwk.get("e"), str):
        raise AuthError(f"token key is no RSA key (kty {jwk.get('kty')!r})")
    try:
        numbers = rsa.RSAPublicNumbers(
            e=int.from_bytes(_unb64u(jwk["e"]), "big"),
            n=int.from_bytes(_unb64u(jwk["n"]), "big"))
        numbers.public_key().verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except cryptography.exceptions.InvalidSignature as exc:
        raise AuthError("token signature does not verify") from exc
    except (ValueError, TypeError) as exc:
        raise AuthError(f"token key unusable: {exc}") from exc


def _check_claims(settings: config.Settings, endpoints: Endpoints,
                  payload: dict[str, Any]) -> Operator:
    if payload.get("iss") != endpoints.issuer:
        raise Refused("token of another issuer")
    aud = payload.get("aud")
    if aud != settings.client_id and not (isinstance(aud, list)
                                          and settings.client_id in aud):
        raise Refused("token audience is not the console's client")
    if payload.get("azp") != settings.client_id:
        raise Refused("token azp is not the console's client")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) < time.time() - LEEWAY_SEC:
        raise Refused("token expired")
    username = payload.get("preferred_username")
    if not isinstance(username, str) or not username:
        raise Refused("token without a username")
    groups = payload.get("groups")
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        groups = []
    # the match is exact, as the login service's verifier: name the group with
    # its full path ("/operators") when the realm's group mapper writes the full
    # path. An unset group makes nobody an operator (the config refuses to
    # start without one anyway: defence in depth)
    operator = bool(settings.operator_group) and settings.operator_group in groups
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise Refused("token without a sub")
    display = payload.get("name")
    return Operator(username=username,
                    display=display if isinstance(display, str) and display else username,
                    groups=tuple(groups), sub=sub, auth_time=_auth_time(payload),
                    operator=operator)


def _auth_time(payload: dict[str, Any]) -> float:
    """The token's ``auth_time`` (when the person last signed in, Unix seconds); 0 for none
    or one that is no number, and 0 is never a fresh login (RT-6.43 step 14)."""
    value = payload.get("auth_time")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


@dataclass
class Sessions:
    """Operator sessions: an opaque cookie token, hashed in memory, to the
    operator; nothing else is kept — a restart logs everyone out, and the
    browser holds nothing but the HttpOnly cookie.

    A session may carry a view (``nats_read.View``: its fleet and its own
    NATS reader, RT-6.43); whatever ends the session — logout, expiry, the
    reader's own end — closes the view, which drops the login's key and
    tokens."""
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    _sessions: dict[str, tuple[float, Operator, Any]] = field(default_factory=dict)
    # each session's ID token, the logout's hint (RT-6.43 step 9); goes with it
    _hints: dict[str, str] = field(default_factory=dict, repr=False)

    def _digest(self, token: str) -> str:
        return hmac.new(self.secret, token.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _close(row: tuple[float, Operator, Any]) -> None:
        close = getattr(row[2], "close", None)
        if close is not None:
            close()

    def issue(self, operator: Operator, ttl: float, view: Any = None,
              per_person: int = 0, id_token: str = "") -> str:
        """A new session; with ``per_person`` the same person's oldest
        sessions are closed until this one is within the cap (by ``sub``,
        else the username), below the login service's own cap."""
        token = secrets.token_urlsafe(32)
        at = time.time()
        for d, row in list(self._sessions.items()):  # sweep: expired sessions go
            if row[0] <= at:
                del self._sessions[d]
                self._hints.pop(d, None)
                self._close(row)
        if per_person > 0:
            who = operator.sub or operator.username
            mine = sorted((row[0], d) for d, row in self._sessions.items()
                          if (row[1].sub or row[1].username) == who)
            for _until, d in mine[:max(0, len(mine) - per_person + 1)]:
                self._hints.pop(d, None)
                self._close(self._sessions.pop(d))
        self._sessions[self._digest(token)] = (at + ttl, operator, view)
        if id_token:
            self._hints[self._digest(token)] = id_token
        return token

    def drop(self, token: str) -> str:
        """Logout: the server ends the session, not only the cookie.
        Returns the session's ID token for the realm's logout, "" if none."""
        digest = self._digest(token)
        hint = self._hints.pop(digest, "")
        row = self._sessions.pop(digest, None)
        if row is None:
            return ""
        self._close(row)
        return hint

    def end(self, view: Any) -> None:
        """The session whose view this is ends (its reader ended it)."""
        for d, row in list(self._sessions.items()):
            if row[2] is view:
                del self._sessions[d]
                self._hints.pop(d, None)
                self._close(row)

    def count(self) -> int:
        """The sessions held right now."""

        return len(self._sessions)

    def views(self) -> list[Any]:
        return [row[2] for row in self._sessions.values() if row[2] is not None]

    def view(self, token: str | None) -> Any:
        """The live session's view, or None."""
        if self.get(token) is None:
            return None
        assert token is not None
        return self._sessions[self._digest(token)][2]

    def get(self, token: str | None, now: float | None = None) -> Operator | None:
        if not token:
            return None
        digest = self._digest(token)
        row = self._sessions.get(digest)
        if row is None:
            return None
        until, operator, _view = row
        at = time.time() if now is None else now
        if at > until:
            del self._sessions[digest]
            self._hints.pop(digest, None)
            self._close(row)
            return None
        return operator


# #793: where the browser goes after a login, a path of this console's own web app only: "/"
# and its query (the view, an agent, an ask), at most this long. Never another host, scheme or
# server route, so the login cannot be turned into an open redirect.
BACK_MAX = 512


def return_path(text: str | None) -> str:
    """The web app's address to return to after the login, or "/" when `text` is none: it must be
    "/" with an optional query (no fragment), printable ASCII without a blank or a backslash, at
    most BACK_MAX characters. Anything else, "//host", "https://…", "/\\host", "/v1/…", "/login",
    is refused as "/" (#793)."""
    if not text or len(text) > BACK_MAX or not text.startswith("/?") and text != "/":
        return "/"
    if any(not (c.isascii() and c.isprintable()) or c.isspace() or c == "\\" for c in text):
        return "/"
    parts = urlsplit(text)
    if parts.scheme or parts.netloc or parts.path != "/" or parts.fragment or "#" in text:
        return "/"
    return text

