"""The join's own login at the host's terminal (ADR-028's amendment of 2026-12-11; RT-6.51
step 2).

``choirbus join`` runs the device flow itself, in the person's own shell: no session exists for
it and no model is part of it, so the code of the login whose approver becomes the agents'
owner reaches no agent, no hook API and no MCP log. The link and the code go to the terminal
only (and the plain link to the desktop's browser). The token is checked as a session checks
it (RT-6.34 step 5: its issuer, its client and the realm role ``offline_access``), and its
``preferred_username`` is the owner. Nothing is kept: the caller revokes the refresh token
once the join file is written or not (``revoke``), so the session's first start asks for one
more approval, checked against the recorded owner.

The rules of the session's login hold here as in ``login.Login``: a discovery document that
names the configured issuer and endpoints on its host, a plain ``verification_uri`` and a code
the person types (never the complete link), the poll's interval, ``slow_down`` and backoff."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TextIO

import httpx

from . import login, login_notice


class Unreachable(login.LoginError):
    """Keycloak did not answer (a network error); the poll tries again."""


@dataclass(frozen=True)
class Who:
    """Whoever approved the join's login."""

    owner: str      # preferred_username, not yet checked as a username (joinfile.owner_name)
    sub: str        # the token's subject; '' where it carries none
    issuer: str     # the login's issuer, as the session's settings name it


@dataclass
class TerminalLogin:
    """One device flow at the terminal; `run` once, then `revoke`."""

    settings: login.Settings
    tty: TextIO
    http: httpx.Client
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.monotonic
    browser: Callable[[str], bool] = login_notice.open_browser
    _endpoints: dict[str, str] = field(default_factory=dict)
    _refresh: str = ""

    def _post(self, url: str, data: dict[str, str]) -> httpx.Response:
        try:
            return self.http.post(url, data=data)
        except httpx.HTTPError as exc:
            raise Unreachable(f"Keycloak not reachable ({type(exc).__name__})") from None

    def _on_site(self, url: str, what: str) -> str:
        if not login.same_site(self.settings.issuer, login.check_url(url, what)):
            raise login.LoginError(f"{what} is not on the issuer's host")
        return url

    def _discover(self) -> dict[str, str]:
        if not self._endpoints:
            try:
                resp = self.http.get(f"{self.settings.issuer}/.well-known/openid-configuration")
                resp.raise_for_status()
                doc = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise login.LoginError(f"Keycloak's discovery document not read ({type(exc).__name__})") from None
            if not isinstance(doc, dict) or str(doc.get("issuer", "")).rstrip("/") != self.settings.issuer:
                raise login.LoginError("Keycloak's discovery document names another issuer")
            for key in ("device_authorization_endpoint", "token_endpoint", "revocation_endpoint"):
                value = doc.get(key)
                if value is None and key == "revocation_endpoint":
                    continue
                if not isinstance(value, str):
                    raise login.LoginError(f"Keycloak's discovery document has no {key}")
                self._endpoints[key] = self._on_site(value, key)
        return self._endpoints

    def run(self) -> Who:
        """The device flow: the link and the code at the terminal, the poll, the token's
        checks. Raises login.LoginError (ApprovalDenied, ApprovalExpired, NoRole) on failure."""
        endpoints = self._discover()
        resp = self._post(endpoints["device_authorization_endpoint"],
                          {"client_id": self.settings.client_id, "scope": login.SCOPE})
        body = login._json(resp)  # noqa: SLF001 - the session's own reading of an answer
        if resp.status_code != 200 or not isinstance(body.get("device_code"), str):
            raise login.LoginError(f"the device authorization was refused ({login._error_of(body, resp)})")  # noqa: SLF001
        uri, _complete, code = login._plain_grant(body)  # noqa: SLF001 - never the complete link
        self._on_site(uri, "verification_uri")
        expires = login._int(body.get("expires_in"), 600)  # noqa: SLF001
        opened = self.browser(uri)
        self.tty.write(f"\nLog in as this host's agents' owner: open {uri}\n"
                       f"{'(opened in your browser) ' if opened else ''}and type the code "
                       f"{code}. It is good for {expires // 60} min. Approve only this login, "
                       "which you just started here.\n")
        self.tty.flush()
        interval = max(1, login._int(body.get("interval"), login.DEFAULT_INTERVAL_SEC))  # noqa: SLF001
        return self._poll(endpoints["token_endpoint"], str(body["device_code"]), interval,
                          self.now() + expires)

    def _poll(self, token_url: str, device_code: str, interval: int, deadline: float) -> Who:
        delay = interval
        while True:
            self.sleep(delay)
            if self.now() > deadline:
                raise login.ApprovalExpired("the device code expired")
            try:
                resp = self._post(token_url, {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_code, "client_id": self.settings.client_id})
            except Unreachable:
                delay = min(delay * 2, login.MAX_BACKOFF_SEC)
                continue
            if resp.status_code >= 500:
                delay = min(delay * 2, login.MAX_BACKOFF_SEC)
                continue
            delay = interval
            body = login._json(resp)  # noqa: SLF001
            if resp.status_code == 200:
                return self._accept(body)
            error = body.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += login.SLOW_DOWN_SEC
                delay = interval
            elif error == "access_denied":
                raise login.ApprovalDenied("the approval was declined")
            elif error == "expired_token":
                raise login.ApprovalExpired("the device code expired")
            else:
                raise login.LoginError(f"the token request failed ({login._error_of(body, resp)})")  # noqa: SLF001

    def _accept(self, body: dict[str, Any]) -> Who:
        """The token's checks, as a session makes them (RT-6.34 step 5); the refresh token is
        held only to be revoked."""
        access, refresh = body.get("access_token"), body.get("refresh_token")
        if isinstance(refresh, str) and refresh:
            self._refresh = refresh
        if not isinstance(access, str) or not access:
            raise login.LoginError("the token response has no access token")
        if not self._refresh:
            raise login.LoginError("the token response has no refresh token (is the offline_access scope allowed?)")
        claims = login.payload_of(access)
        if str(claims.get("iss", "")).rstrip("/") != self.settings.issuer:
            raise login.LoginError("the access token comes from another issuer")
        if claims.get("azp") != self.settings.client_id:
            raise login.LoginError("the access token was issued to another client")
        realm = claims.get("realm_access")
        roles = realm.get("roles") if isinstance(realm, dict) else None
        if not isinstance(roles, list) or login.ROLE not in roles:
            raise login.NoRole(f"the access token does not carry the realm role {login.ROLE}")
        who, sub = claims.get("preferred_username"), claims.get("sub")
        if not isinstance(who, str) or not who:
            raise login.LoginError("the access token names no preferred_username")
        return Who(owner=who, sub=sub if isinstance(sub, str) else "", issuer=self.settings.issuer)

    def revoke(self) -> bool:
        """Revoke the held refresh token in Keycloak; True when it was revoked or none was
        held. Best effort: the join keeps no token either way."""
        token, self._refresh = self._refresh, ""
        if not token:
            return True
        try:
            url = self._discover().get("revocation_endpoint")
            if not url:
                return False
            resp = self._post(url, {"token": token, "token_type_hint": "refresh_token",
                                    "client_id": self.settings.client_id})
        except login.LoginError:
            return False
        return resp.status_code == 200


def client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """The HTTP client the join's login talks to Keycloak with: no redirect followed, the
    session's timeout."""
    return httpx.Client(transport=transport, timeout=login.HTTP_TIMEOUT_SEC, follow_redirects=False)


def settings_of(served_settings: dict[str, str]) -> login.Settings:
    """The login's issuer and client from the console's checked answer; LoginError when it
    serves none, or a wrong one."""
    issuer = served_settings.get("CB_LOGIN_ISSUER", "").strip()
    client = served_settings.get("CB_LOGIN_CLIENT_ID", "").strip()
    if not issuer or not client:
        raise login.ConfigError("the console serves no login (CB_LOGIN_ISSUER, CB_LOGIN_CLIENT_ID), "
                                "and the agents' owner comes from a login (ADR-028)")
    login.check_url(issuer, "CB_LOGIN_ISSUER")
    return login.Settings(issuer=issuer.rstrip("/"), client_id=client)
