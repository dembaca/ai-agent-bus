"""The device flow against a real Keycloak (RT-6.34): no fake of the flow. The test plays the
human by driving Keycloak's own HTML forms. Needs docker: skipped unless MM_TEST_KEYCLOAK=1 (keycloak.yml
sets it), and with it, no docker or a container that does not start is a failure, not a skip.

Image pinned exactly, realm from tests/keycloak/realm.json (public client `agent-bus`, device
grant only, consent required, audience and group mappers; users alice and mallory; device code
lifespan 10 s). Run: `uv run --directory mcp pytest -q -m keycloak`.
"""

import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from choirbus import keystore, login

pytestmark = pytest.mark.keycloak

IMAGE = "quay.io/keycloak/keycloak:26.4.2"
REALM = Path(__file__).parent / "keycloak" / "realm.json"
PASSWORDS = {"alice": "alice-test-pw", "mallory": "mallory-test-pw"}
CLIENT = "agent-bus"


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.fixture(scope="module")
def issuer() -> Iterator[str]:
    # Only in their own workflow (keycloak.yml): a runner with docker would
    # otherwise start Keycloak in every test job too.
    if os.environ.get("MM_TEST_KEYCLOAK") != "1":
        pytest.skip("MM_TEST_KEYCLOAK=1 is not set (keycloak.yml sets it)")
    if not _docker_ok():
        pytest.fail("MM_TEST_KEYCLOAK=1 is set but docker is not available")
    name = f"mm-login-kc-{uuid.uuid4().hex[:8]}"
    run = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::8080",
         "-e", "KC_BOOTSTRAP_ADMIN_USERNAME=admin", "-e", "KC_BOOTSTRAP_ADMIN_PASSWORD=admin-test-only",
         "-v", f"{REALM}:/opt/keycloak/data/import/realm.json:ro",
         IMAGE, "start-dev", "--import-realm"],
        capture_output=True, text=True, timeout=600)
    if run.returncode != 0:
        pytest.fail(f"keycloak container did not start: {run.stderr.strip()[:200]}")
    try:
        mapping = subprocess.run(["docker", "port", name, "8080/tcp"], capture_output=True, text=True,
                                 check=True).stdout.split()[0]
        url = f"http://127.0.0.1:{mapping.rsplit(':', 1)[1]}/realms/bus"
        deadline = time.time() + 240
        while True:
            try:
                if httpx.get(f"{url}/.well-known/openid-configuration", timeout=5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.time() > deadline:
                logs = subprocess.run(["docker", "logs", "--tail", "30", name], capture_output=True, text=True)
                pytest.fail(f"keycloak did not come up:\n{logs.stdout[-1500:]}{logs.stderr[-1500:]}")
            time.sleep(2)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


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


class _Browser:
    """Just enough of a browser for Keycloak's forms: it follows redirects and
    keeps every cookie it is given, whatever its Secure, SameSite or domain
    attributes (Keycloak 26 marks its session cookies Secure, and the test
    realm runs on plain http on loopback, where Python's cookie jar would drop
    them and Keycloak would answer "Restart login cookie not found")."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.cookies: dict[str, str] = {}

    async def go(self, method: str, url: str, data: dict | None = None) -> httpx.Response:
        for _ in range(10):
            # A browser's Accept: Keycloak answers a POST to /device as a client's device request
            # (invalid_client) unless HTML is asked for, as on its code page's form.
            headers = {"Accept": "text/html"}
            if self.cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            resp = await self.client.request(method, url, data=data, headers=headers)
            for raw in resp.headers.get_list("set-cookie"):
                name, _, rest = raw.partition("=")
                value = rest.split(";", 1)[0]
                if value and "max-age=0" not in raw.lower():
                    self.cookies[name.strip()] = value
                else:
                    self.cookies.pop(name.strip(), None)
            if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                url = str(resp.url.join(resp.headers["location"]))
                method, data = ("GET", None) if resp.status_code in (301, 302, 303) else (method, data)
                continue
            return resp
        raise AssertionError("too many redirects")


async def play_human(link: str, user: str, *, approve: bool = True, code: str = "") -> None:
    """Open the approval link, type the code, log in and answer the consent page, as a person in a
    browser. The bus hands out only the plain link, where Keycloak asks for the code (RT-6.34)."""
    async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
        browser = _Browser(client)
        page = await browser.go("GET", link)
        typed = False
        for _ in range(8):
            parser = _Form()
            parser.feed(page.text)
            # What the simulated human sees, for the CI log: no secrets here,
            # the test realm's pages only.
            print(f"play_human[{user}]: {page.status_code} {page.url.path} forms="
                  f"{[(f['action'].split('?')[0], sorted(f['fields']), sorted(f['buttons'])) for f in parser.forms]}",
                  flush=True)
            if not parser.forms:
                if page.status_code >= 400:
                    body = page.text.split("<body", 1)[-1]
                    text = " ".join(re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", body,
                                           flags=re.S).split())
                    print(f"play_human[{user}]: cookies={sorted(browser.cookies)} text={text[:400]!r}", flush=True)
                return
            form = parser.forms[0]
            data = dict(form["fields"])
            if "device_user_code" in data:  # Keycloak's code page: the code the server showed
                assert code and not typed, "Keycloak asked for the code again: refused"
                data["device_user_code"], typed = code, True
            elif "username" in data or "password" in data:
                data["username"], data["password"] = user, PASSWORDS[user]
            elif form["buttons"]:
                want = "accept" if approve else "cancel"
                assert want in form["buttons"], f"no {want} button: {sorted(form['buttons'])}"
                data[want] = form["buttons"][want] or ("Yes" if approve else "No")
            page = await browser.go("POST", str(page.url.join(form["action"])), data=data)
        raise AssertionError("Keycloak's forms did not end")


class Human:
    """A notifier whose human opens the link at once, in the background."""

    def __init__(self, user: str, *, approve: bool = True, answer: bool = True) -> None:
        self.user, self.approve, self.answer = user, approve, answer
        self.events: list[str] = []
        self.links: list[str] = []
        self._tasks: list[asyncio.Task] = []

    async def waiting(self, grant: login.DeviceGrant) -> None:
        self.events.append("waiting")
        self.links.append(grant.verification_uri)
        if self.answer:
            task = asyncio.create_task(play_human(grant.verification_uri, self.user, approve=self.approve,
                                                      code=grant.user_code))
            # A failure in the forms shows in the log at once, not only as an
            # expired code later.
            task.add_done_callback(lambda t: t.cancelled() or t.exception() is None
                                   or print(f"play_human failed: {t.exception()!r}", flush=True))
            self._tasks.append(task)

    async def settled(self, outcome: str) -> None:
        self.events.append(f"settled:{outcome}")
        for t in self._tasks:
            await t

    async def refused(self) -> None:
        self.events.append("refused")


def stored(store: keystore.KeyStore, issuer: str, human: str = "alice", client: str = CLIENT) -> str | None:
    """The refresh token stored for (issuer, client, human), or None."""
    raw = store.load(keystore.refresh_entry(issuer, client, human))
    return json.loads(raw)["token"] if raw else None


def make(issuer: str, store: keystore.KeyStore, human: str, who: Human, **kw) -> login.Login:
    return login.Login(login.Settings(issuer, CLIENT, kw.pop("nkey", "ephemeral")), store=store,
                       human=lambda: human, notifier=who, **kw)


async def test_first_approval_delivers_a_token_for_the_client(issuer):
    store, who = keystore.Ephemeral(), Human("alice")
    token = await make(issuer, store, "alice", who).access_token()
    claims = login.payload_of(token)
    assert claims["preferred_username"] == "alice"
    assert CLIENT in (claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]])
    assert claims["azp"] == CLIENT and claims["groups"] == ["approvers"]
    assert claims["iss"] == issuer and "offline_access" in claims["realm_access"]["roles"]
    assert who.events == ["waiting", "settled:approved"]
    assert stored(store, issuer)


class Recorder(httpx.AsyncHTTPTransport):
    """The real transport, noting every refresh token the host sends."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []
        self.revoked: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        m = re.search(rb"(?:^|&)refresh_token=([^&]+)", request.content)
        if m:
            self.sent.append(m.group(1).decode())
        m = re.search(rb"(?:^|&)token=([^&]+)", request.content)
        if m and request.url.path.endswith("/revoke"):
            self.revoked.append(m.group(1).decode())
        return await super().handle_async_request(request)


async def test_refresh_rotates_and_the_old_token_is_never_used_again(issuer):
    store, who, clock, rec = keystore.Ephemeral(), Human("alice"), [time.time()], Recorder()
    lg = make(issuer, store, "alice", who, now=lambda: clock[0], http=httpx.AsyncClient(transport=rec))
    first = await lg.access_token()
    r1 = stored(store, issuer)
    clock[0] += 290  # 10 s left in the host's view: a refresh
    second = await lg.access_token()
    r2 = stored(store, issuer)
    assert second != first and r1 and r2 and r1 != r2
    assert who.events == ["waiting", "settled:approved"]  # no second approval
    clock[0] += 290
    await lg.access_token()
    r3 = stored(store, issuer)
    assert r3 and r3 not in (r1, r2)
    assert rec.sent == [r1, r2]  # each one sent once, never again once replaced


async def test_the_access_token_names_the_login_and_a_refresh_keeps_it(issuer):
    """#628 (RT-6.43 step 2): the login service grants a person's answer right only within 600 s
    of the token's `auth_time`, which the console reads from the access token, and which a
    refresh must keep (a renewal is no new login). The realm's default scopes put it into the
    access token (Keycloak 25 and later: the `basic` scope); this client stands for the
    console's, whose standard flow writes the same claim."""
    store, who, clock = keystore.Ephemeral(), Human("alice"), [time.time()]
    lg = make(issuer, store, "alice", who, now=lambda: clock[0])
    first = login.payload_of(await lg.access_token())
    at = first.get("auth_time")
    assert type(at) is int and 0 < at <= time.time() + 5, first.keys()
    await asyncio.sleep(1.1)        # a refresh a second later would carry a newer time if it moved it
    clock[0] += 290                 # 10 s left in the host's view: a refresh
    second = login.payload_of(await lg.access_token())
    assert second["iat"] > first["iat"] and second.get("auth_time") == at
    assert who.events == ["waiting", "settled:approved"]  # a refresh, no second approval


async def test_two_logins_on_one_directory_both_get_a_token_after_one_approval(issuer, tmp_path):
    files, who, rec = keystore.HostFile(tmp_path / "login"), Human("alice"), Recorder()
    one = make(issuer, files, "alice", who, http=httpx.AsyncClient(transport=rec))
    two = make(issuer, keystore.HostFile(tmp_path / "login"), "alice", who, http=httpx.AsyncClient(transport=rec))
    first, second = await asyncio.gather(one.access_token(), two.access_token())
    for token in (first, second):
        assert login.payload_of(token)["preferred_username"] == "alice"
    assert who.events == ["waiting", "settled:approved"]  # one approval
    assert len(rec.sent) == 1  # the second refreshed with what the first stored, not with its own old one


async def test_a_refresh_token_is_never_sent_twice_across_two_logins(issuer, tmp_path):
    files, who, rec, clock = keystore.HostFile(tmp_path / "login"), Human("alice"), Recorder(), [time.time()]
    one = make(issuer, files, "alice", who, now=lambda: clock[0], http=httpx.AsyncClient(transport=rec))
    two = make(issuer, files, "alice", Human("alice", answer=False), now=lambda: clock[0],
               http=httpx.AsyncClient(transport=rec))
    await one.access_token()
    r1 = stored(files, issuer)
    clock[0] += 290
    await one.access_token()          # sends r1, stores r2
    r2 = stored(files, issuer)
    await two.access_token()          # a second Login on the same file: it sends r2, never r1
    clock[0] += 290
    await one.access_token()          # and the first goes on with what the second stored
    assert r1 and r2 and rec.sent[:2] == [r1, r2]
    assert len(rec.sent) == len(set(rec.sent)) == 3
    assert who.events == ["waiting", "settled:approved"]


async def test_a_stored_refresh_token_resumes_without_a_new_approval(issuer, tmp_path):
    files = keystore.HostFile(tmp_path / "login")
    await make(issuer, files, "alice", Human("alice")).access_token()
    assert stored(files, issuer)
    again = Human("alice", answer=False)
    token = await make(issuer, files, "alice", again).access_token()
    assert login.payload_of(token)["preferred_username"] == "alice"
    assert again.events == []


async def test_a_revoked_refresh_token_starts_a_new_approval(issuer):
    store = keystore.Ephemeral()
    store.save(keystore.refresh_entry(issuer, CLIENT, "alice"), json.dumps(
        {"issuer": issuer, "client_id": CLIENT, "human": "alice", "token": "not-a-token-keycloak-knows"}))
    who = Human("alice")
    await make(issuer, store, "alice", who).access_token()
    assert who.events == ["waiting", "settled:approved"]


async def test_a_denied_approval(issuer):
    store, who = keystore.Ephemeral(), Human("alice", approve=False)
    with pytest.raises(login.ApprovalDenied):
        await make(issuer, store, "alice", who).access_token()
    assert who.events == ["waiting", "settled:denied"]
    assert stored(store, issuer) is None


async def test_an_expired_code(issuer):
    store, who = keystore.Ephemeral(), Human("alice", answer=False)
    short = login.Login(login.Settings(issuer, "agent-bus-short", "ephemeral"), store=store,
                        human=lambda: "alice", notifier=who)
    with pytest.raises(login.ApprovalExpired):
        await short.access_token()  # this client's device codes live 5 s
    assert who.events == ["waiting", "settled:expired"]
    assert stored(store, issuer) is None


async def test_approval_by_another_user_is_refused_and_the_tokens_are_dropped(issuer, caplog):
    store, who = keystore.Ephemeral(), Human("mallory")
    lg = make(issuer, store, "alice", who)
    with pytest.raises(login.WrongHuman):
        await lg.access_token()
    assert who.events == ["waiting", "refused", "settled:refused"]
    assert stored(store, issuer) is None
    assert re.search(r"eyJ", caplog.text) is None


async def test_mallorys_refresh_token_is_revoked_in_keycloak(issuer):
    store, who, rec = keystore.Ephemeral(), Human("mallory"), Recorder()
    lg = make(issuer, store, "alice", who, http=httpx.AsyncClient(transport=rec))
    with pytest.raises(login.WrongHuman):
        await lg.access_token()
    assert len(rec.revoked) == 1
    # a refresh with the token that was revoked now fails
    async with httpx.AsyncClient() as client:
        meta = (await client.get(f"{issuer}/.well-known/openid-configuration")).json()
        resp = await client.post(meta["token_endpoint"], data={
            "grant_type": "refresh_token", "refresh_token": rec.revoked[0], "client_id": CLIENT})
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("nkey", ["ephemeral", "host"])
async def test_both_nkey_stores_with_a_real_login(issuer, tmp_path, nkey):
    files = keystore.HostFile(tmp_path / "login")
    lg = make(issuer, files, "alice", Human("alice"), nkey=nkey)
    await lg.access_token()
    public = lg.nkey().public_key
    again = make(issuer, files, "alice", Human("alice", answer=False), nkey=nkey)
    assert (again.nkey().public_key == public) is (nkey == "host")
    assert (files.load(keystore.NKEY_SEED) is not None) is (nkey == "host")
    assert stored(files, issuer)  # the refresh token persists either way
