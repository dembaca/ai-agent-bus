#!/usr/bin/env python3
"""Answer a Keycloak device login as a person of the test realm, without a browser.

    ./approve.py <verification link> [alice|mallory] [--deny]

The local stack's stand-in for the human at the approval page (smoke rows, the
`authd dir` logins of dir.sh): it opens the link, logs in with the test realm's
password and presses "Yes" (or "No" with --deny), as
mcp/tests/test_login_keycloak.py's play_human does. Standard library only, so
it runs wherever python3 does. The passwords are the test realm's
(mcp/tests/keycloak/realm.json), never a real one.

Exit 0 when Keycloak's last page has no form left (approved or denied), 1 when
its forms did not end or a page failed.
"""

from __future__ import annotations

import html
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

PASSWORDS = {"alice": "alice-test-pw", "mallory": "mallory-test-pw"}


class _Form(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.forms.append({"action": html.unescape(a.get("action") or ""), "fields": {}, "buttons": {}})
        elif tag in ("input", "button") and self.forms and a.get("name"):
            kind = (a.get("type") or "text").lower()
            bucket = "buttons" if kind in ("submit", "button") or tag == "button" else "fields"
            self.forms[-1][bucket][a["name"]] = a.get("value") or ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _Browser:
    """Follows redirects and keeps every cookie, whatever its Secure flag: the
    stack's Keycloak runs on plain http on localhost, where Keycloak 26's Secure
    session cookies would otherwise be dropped ("Restart login cookie not found")."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.cookies: dict[str, str] = {}

    def go(self, method: str, url: str, data: dict | None = None) -> tuple[int, str, str]:
        for _ in range(10):
            body = urllib.parse.urlencode(data).encode() if data is not None else None
            req = urllib.request.Request(url, data=body, method=method)
            if self.cookies:
                req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in self.cookies.items()))
            try:
                resp = self.opener.open(req, timeout=30)
            except urllib.error.HTTPError as e:
                resp = e
            for raw in resp.headers.get_all("Set-Cookie") or []:
                name, _, rest = raw.partition("=")
                value = rest.split(";", 1)[0]
                if value and "max-age=0" not in raw.lower():
                    self.cookies[name.strip()] = value
                else:
                    self.cookies.pop(name.strip(), None)
            status = resp.status if hasattr(resp, "status") else resp.code
            location = resp.headers.get("Location")
            if status in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location)
                if status in (301, 302, 303):
                    method, data = "GET", None
                continue
            return status, url, resp.read().decode("utf-8", "replace")
        raise SystemExit("approve: too many redirects")


def _text(page: str) -> str:
    body = page.split("<body", 1)[-1]
    return " ".join(re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", body, flags=re.S).split())


def play(link: str, user: str, approve: bool) -> int:
    browser = _Browser()
    status, url, page = browser.go("GET", link)
    for _ in range(8):
        parser = _Form()
        parser.feed(page)
        if not parser.forms:
            print(f"approve[{user}]: {status} {_text(page)[:200]}", file=sys.stderr)
            return 0 if status < 400 else 1
        form = parser.forms[0]
        data = dict(form["fields"])
        if "username" in data or "password" in data:
            data["username"], data["password"] = user, PASSWORDS[user]
        elif form["buttons"]:
            want = "accept" if approve else "cancel"
            if want not in form["buttons"]:
                print(f"approve[{user}]: no {want} button: {sorted(form['buttons'])}", file=sys.stderr)
                return 1
            data[want] = form["buttons"][want] or ("Yes" if approve else "No")
        status, url, page = browser.go("POST", urllib.parse.urljoin(url, form["action"]), data)
    print(f"approve[{user}]: Keycloak's forms did not end", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--deny"]
    if not args or len(args) > 2 or (len(args) == 2 and args[1] not in PASSWORDS):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    return play(args[0], args[1] if len(args) == 2 else "alice", "--deny" not in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
