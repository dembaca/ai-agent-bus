"""RT-6.34 steps 9-11: the login's state (`Login.state`, `bus_info.login`, `GET /v1/login/state`),
a new approval on demand (`POST /v1/login/again`, the login command) with the decline backoff,
and the outbound check that keeps the waiting approval's code and link off the bus."""

import asyncio
import json
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_login import ISSUER, Note, Script, jwt, mk

from choirbus import hookapi, hostjoin, keystore, login, nobot, server

CODE = "BCDF-GHJK"
LINK = f"{ISSUER}/device"
FULL = f"{LINK}?user_code={CODE}"
# Shaped like what a provider may echo, built at run time: a signed token, a device code, a query.
TOKEN = jwt("mallory")
DEVICE = "GmRhmhcxhwAzkoEqiMEg" + "_DnyEysNkuNhszIySk9eS4"
QUERY_VALUE = "SplxlOBeZQQYbYS6" + "WxSbIA"


def _grant(**over: Any) -> login.DeviceGrant:
    return login.DeviceGrant(**{"verification_uri": LINK, "verification_uri_complete": FULL,
                                "user_code": CODE, "expires_in": 600, **over})


def _waiting(lg: login.Login, by: str = "link") -> login.Login:
    lg._pending, lg._pending_until, lg._pending_by = _grant(), lg._now() + 600, by
    return lg


class Asked(Note):
    """A notifier that asked the responsible human by DM, as DMNotifier does."""

    async def waiting(self, grant):
        await super().waiting(grant)
        return "approval"


class Declines(Script):
    """Every device approval is declined until `approve` is set."""

    def __init__(self) -> None:
        super().__init__(device_errors=())
        self.approve = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "grant_type" in body and "device_code" in body and not self.approve:
            return httpx.Response(400, json={"error": "access_denied"})
        return super().__call__(request)


def _clocked(store: keystore.KeyStore, script: Script, clock: list[float], **kw: Any) -> login.Login:
    return mk(store, transport=httpx.MockTransport(script), notifier=kw.pop("notifier", Note()),
              now=lambda: clock[0], wall=lambda: clock[0], **kw)


# --- the state, per state (RT-6.34 step 9) --------------------------------------------------

def test_no_login_is_state_none():
    assert login.describe(None) == {"state": "none", "reason": "no NATS login runs in this session"}


def test_a_new_login_is_starting():
    assert mk().state().state == "starting"
    assert login.describe(mk().state())["reason"] == "the NATS login is under way"


def test_waiting_by_link_names_the_checked_link_and_code_and_the_time_left():
    clock = [1000.0]
    lg = _waiting(mk(now=lambda: clock[0]))
    clock[0] += 100
    snap = lg.state()
    assert (snap.state, snap.by, snap.left) == ("waiting", "link", 500)
    assert login.describe(snap) == {
        "state": "waiting", "by": "link", "link": LINK, "code": CODE, "expires_in": 500,
        "reason": "waiting for the device login: the link and the code are at this machine",
        "tell_human": login.TELL_HUMAN}  # #670: shown in the reply where the human sees only it
    assert "never on the bus" in login.TELL_HUMAN and "your own reply" in login.TELL_HUMAN
    lg.shown()  # the terminal line went out: the state still says what waits
    assert login.describe(lg.state())["code"] == CODE
    assert CODE not in repr(snap) and "kc.example" not in repr(snap)


def test_a_foreign_link_is_never_in_the_state():
    """pending_line's check: a link off the issuer's host shows neither link nor code."""
    lg = mk(now=lambda: 0.0)
    lg._pending, lg._pending_until = _grant(verification_uri="https://evil.example/d",
                                            verification_uri_complete="https://evil.example/d?c=1"), 600.0
    got = login.describe(lg.state())
    assert got["state"] == "waiting" and "link" not in got and "code" not in got


async def test_waiting_by_approval_when_the_human_was_asked_by_dm():
    seen: list[dict[str, Any]] = []
    lg = mk(transport=httpx.MockTransport(Script()), notifier=Asked())
    real_poll = lg._poll

    async def poll(*a: Any) -> str:
        seen.append(login.describe(lg.state()))
        return await real_poll(*a)

    lg._poll = poll  # type: ignore[method-assign]
    await lg.access_token()
    assert seen[0]["state"] == "waiting" and seen[0]["by"] == "approval"
    assert "direct message" in seen[0]["reason"]
    assert login.describe(lg.state()) == {"state": "token", "reason": login._REASONS["token"]}


async def test_the_dm_notifier_and_combined_say_approval():
    from choirbus import login_notice

    class Part:
        def __init__(self, by: str | None) -> None:
            self.by = by

        async def waiting(self, grant: Any) -> str | None:
            return self.by

    assert await login_notice.Combined(Part(None), Part("approval")).waiting(_grant()) == "approval"
    assert await login_notice.Combined(Part(None)).waiting(_grant()) is None


async def test_a_decline_is_cooling_and_names_why_and_when():
    clock = [1000.0]
    lg = _clocked(keystore.Ephemeral(), Declines(), clock)
    with pytest.raises(login.ApprovalDenied):
        await lg.access_token()
    assert login.describe(lg.state()) == {
        "state": "cooling", "again_in": 61,
        "reason": "the last approval was declined; a new one can start in 61 s"}


async def test_after_the_cooldown_the_last_failure_is_the_error():
    clock = [1000.0]
    lg = _clocked(keystore.Ephemeral(), Script(), clock, notifier=None)
    with pytest.raises(login.NotifyError):
        await lg.access_token()
    assert lg.state().state == "cooling"
    assert "(NotifyError: no way to tell the human about the approval)" in login.describe(
        lg.state(), server._cause_text)["reason"]
    clock[0] += 61
    assert login.describe(lg.state(), server._cause_text) == {
        "state": "error",
        "reason": "the last login failed: NotifyError: no way to tell the human about the approval"}


async def test_keycloak_unreachable_at_the_start_is_cooling_with_its_reason_then_error():
    """A request that fails before any approval (Keycloak not reachable at the discovery) cools
    down like any failed approval, so `again` and the next reconnect cannot hammer Keycloak, and
    says why; once the cooldown ran out it is `error` with the same reason (RT-6.34 steps 3, 9).
    The reason reads whole: the word gate no longer takes Keycloak's name for a key."""
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    clock = [1000.0]
    lg = mk(keystore.Ephemeral(), transport=httpx.MockTransport(down), notifier=Note(),
            now=lambda: clock[0], wall=lambda: clock[0])
    with pytest.raises(login.LoginError):
        await lg.access_token()
    cause = "LoginError: Keycloak's discovery document not read (ConnectError)"
    assert login.describe(lg.state(), server._cause_text) == {
        "state": "cooling", "again_in": 61,
        "reason": f"the last approval failed ({cause}); a new one can start in 61 s"}
    clock[0] += 61
    assert login.describe(lg.state(), server._cause_text) == {
        "state": "error", "reason": f"the last login failed: {cause}"}


async def test_a_cooldown_refusal_keeps_the_error_behind_it():
    clock = [1000.0]
    lg = _clocked(keystore.Ephemeral(), Script(), clock, notifier=None)
    with pytest.raises(login.NotifyError):
        await lg.access_token()
    with pytest.raises(login.CoolingDown):
        await lg.access_token()
    assert isinstance(lg._last_error, login.NotifyError)


@pytest.mark.parametrize("text", [
    f"the request failed ({TOKEN})",
    f"provider said: {DEVICE} at https://kc.example.test/cb?x={QUERY_VALUE}&state=xyz",
    f"refused {DEVICE} for https://kc.example.test/x#frag=xyz",
    f"the token request failed: device_code={DEVICE} https://kc.example.test/cb?x={QUERY_VALUE}",
])
def test_a_providers_text_shows_no_token_device_code_or_query(text):
    """The cause goes through the server's rule (`_cause_text`): a LoginError is no BusError,
    so the word gate hides it whole or redacts what looks like a credential; a URL keeps no
    query or fragment."""
    for snap in (login.LoginState("error", error=login.LoginError(text)),
                 login.LoginState("cooling", why="failed", again_in=5, error=login.LoginError(text))):
        shown = json.dumps(login.describe(snap, server._cause_text))
        for bad in (TOKEN.split(".")[1][:12], DEVICE[:12], QUERY_VALUE, "state=xyz", "frag", "?"):
            assert bad not in shown, (bad, shown)


# --- the decline backoff (RT-6.34 step 10) ---------------------------------------------------

async def _decline(lg: login.Login, clock: list[float]) -> int:
    """One declined approval; the cooldown it set, in seconds."""
    with pytest.raises(login.ApprovalDenied):
        await lg.access_token()
    return round(lg._cooldown_until - clock[0])


async def test_declines_in_a_row_cool_down_1_5_15_then_60_minutes(tmp_path):
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    lg = _clocked(store, Declines(), clock)
    spans = []
    for _ in range(5):
        spans.append(await _decline(lg, clock))
        with pytest.raises(login.CoolingDown):
            await lg.access_token()  # never shortened
        clock[0] += spans[-1] + 1
    assert spans == [60, 300, 900, 3600, 3600]


async def test_the_count_survives_a_restart_and_an_old_mark_still_reads(tmp_path):
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    entry = keystore.cooldown_entry(ISSUER, "agent-bus", "alice")
    first = _clocked(store, Declines(), clock)
    await _decline(first, clock)
    assert (store.load(entry) or "").split(" ", 1)[1] == "was declined"  # the old form for one
    clock[0] += 61
    assert await _decline(first, clock) == 300
    assert (store.load(entry) or "").endswith("was declined declines=2")
    clock[0] += 301
    second = _clocked(store, Declines(), clock)  # a restart: a new process on the same store
    assert await _decline(second, clock) == 900
    # A mark written before 0.110.0 has no count: one decline.
    store.save(entry, f"{clock[0] - 1} was declined")
    third = _clocked(store, Declines(), clock)
    assert await _decline(third, clock) == 300


async def test_a_removed_mark_keeps_the_count_in_this_process(tmp_path):
    """The crown's read of c2685467: the decline count lives in memory too; a removed mark (the
    agent's shell can write the store under corral) resets it only across a restart, and only
    an approval resets it within one (RT-6.34 step 10 and its row)."""
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    entry = keystore.cooldown_entry(ISSUER, "agent-bus", "alice")
    lg = _clocked(store, Declines(), clock)
    for wait in (60, 300, 900):
        assert await _decline(lg, clock) == wait
        clock[0] += wait + 1
    store.delete(entry)
    assert await _decline(lg, clock) == 3600


async def test_a_restart_inside_the_backoff_keeps_its_length(tmp_path):
    """The cap against a clock that went back is the mark's own span, not 60 s."""
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    lg = _clocked(store, Declines(), clock)
    await _decline(lg, clock)
    clock[0] += 61
    await _decline(lg, clock)  # 300 s
    clock[0] += 100
    again = _clocked(store, Declines(), clock)
    with pytest.raises(login.CoolingDown, match="a new one starts in 201 s"):
        await again.access_token()


async def test_an_approval_resets_the_count(tmp_path):
    clock, store, script = [1000.0], keystore.HostFile(tmp_path / "login"), Declines()
    lg = _clocked(store, script, clock)
    await _decline(lg, clock)
    clock[0] += 61
    await _decline(lg, clock)
    clock[0] += 301
    script.approve = True
    assert await lg.access_token()
    assert store.load(keystore.cooldown_entry(ISSUER, "agent-bus", "alice")) is None
    lg._tokens = type(lg._tokens)()  # the token is gone and the refresh is refused: a new approval
    script.approve, script.invalid_grant = False, True
    assert await _decline(lg, clock) == 60


async def test_expiry_stays_at_a_minute_and_keeps_the_count(tmp_path):
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    entry = keystore.cooldown_entry(ISSUER, "agent-bus", "alice")
    await _decline(_clocked(store, Declines(), clock), clock)
    clock[0] += 61
    lg = _clocked(store, Script(device_errors=("expired_token",)), clock)
    with pytest.raises(login.ApprovalExpired):
        await lg.access_token()
    assert round(lg._cooldown_until - clock[0]) == 60
    assert (store.load(entry) or "").endswith("expired declines=1")
    clock[0] += 61
    assert await _decline(_clocked(store, Declines(), clock), clock) == 300  # the second decline


@pytest.mark.parametrize("error", ["refused", "failed"])
async def test_a_refusal_or_a_failure_stays_at_a_minute(tmp_path, error):
    clock, store = [1000.0], keystore.HostFile(tmp_path / "login")
    await _decline(_clocked(store, Declines(), clock), clock)
    clock[0] += 61
    script = Script(user="mallory") if error == "refused" else Script()
    lg = _clocked(store, script, clock, **({} if error == "refused" else {"notifier": None}))
    with pytest.raises(login.LoginError):
        await lg.access_token()
    assert round(lg._cooldown_until - clock[0]) == 60 and lg._declines == 1


def test_cooling_names_the_declines_in_a_row():
    snap = login.LoginState("cooling", why="was declined", again_in=301, declines=2)
    assert login.describe(snap)["reason"] == (
        "the last approval was declined, 2 times in a row; a new one can start in 301 s")


# --- a new approval on demand (RT-6.34 step 10) ----------------------------------------------

async def test_again_never_reaches_the_person_while_a_grant_waits_or_a_token_is_held():
    note = Note()
    lg = _waiting(mk(transport=httpx.MockTransport(Script()), notifier=note))
    assert lg.again() == "" and lg._again_task is None and note.events == []
    lg._pending = None
    await lg.access_token()  # approved: a token
    events = list(note.events)
    assert lg.again() == "" and lg._again_task is None
    await asyncio.sleep(0)
    assert note.events == events


async def test_again_never_shortens_the_cooldown():
    clock, script = [1000.0], Declines()
    lg = _clocked(keystore.Ephemeral(), script, clock)
    await _decline(lg, clock)
    asked = script.device_requests
    assert lg.again() == "" and lg._again_task is None
    clock[0] += 30
    assert lg.again() == "" and script.device_requests == asked
    assert lg.state().state == "cooling"


async def test_again_starts_an_approval_after_an_error_and_is_starting_at_once():
    note = Note()
    lg = _clocked(keystore.Ephemeral(), Script(), [1000.0], notifier=note)
    lg._last_error = login.ApprovalExpired("the device code expired")
    assert lg.state().state == "error"
    assert lg.again() == ""
    assert lg.state().state == "starting"
    assert lg._again_task is not None
    await lg._again_task
    assert note.events == ["waiting", "settled:approved"] and lg.state().state == "token"
    # #772: the "logged in as" of /choirbus:join, the token's person as checked
    assert lg.state().user == "alice"


async def test_at_most_four_new_approvals_an_hour():
    clock = [1000.0]
    lg = _clocked(keystore.Ephemeral(), Script(), clock, notifier=None)  # every approval fails
    for _ in range(login.AGAIN_MAX):
        assert lg.again() == ""
        assert lg._again_task is not None
        await lg._again_task
        assert lg.state().state == "cooling"
        clock[0] += 61
    assert lg.again() == login.AGAIN_CAP_REASON
    clock[0] += login.AGAIN_WINDOW_SEC - 4 * 61 + 1  # the first one left the hour
    assert lg.again() == ""
    assert lg._again_task is not None
    await lg._again_task


async def test_stop_cancels_a_request_again_started(monkeypatch):
    lg = _clocked(keystore.Ephemeral(), Script(), [1000.0], notifier=Note())
    lg._last_error = login.ApprovalExpired("x")
    assert lg.again() == ""
    task = lg._again_task
    monkeypatch.setattr(login, "_current", lg)
    login.stop()
    assert task is not None
    await asyncio.sleep(0)
    assert task.cancelled() and lg._again_task is None


# --- the outbound check (RT-6.34 step 11) ----------------------------------------------------

@pytest.mark.parametrize("text", [
    f"the code is {CODE}", "code bcdf-ghjk", "BCDFGHJK", "b c d f g h j k", "BCDF ghjk", "BCDF_GHJK",
    "BCDF‐GHJK", "ＢＣＤＦ－ＧＨＪＫ", FULL, LINK,
    LINK.removeprefix("https://"), "see kc.example.test/realms/bus/device/ now",
    "HTTPS://KC.EXAMPLE.TEST/REALMS/BUS/DEVICE", "kc.example.test%2Frealms%2Fbus%2Fdevice",
    "kc.example.test%252Frealms%252Fbus%252Fdevice", "BCDF%2DGHJK", "BCDF%252DGHJK",
    "https%3A%2F%2Fkc.example.test%2Frealms%2Fbus%2Fdevice",
])
def test_every_spelling_of_the_code_or_the_link_is_caught(text):
    assert _waiting(mk()).carries(text)


@pytest.mark.parametrize("text", [
    "an ordinary post about the login service at kc.example.test",  # the host alone passes
    f"{ISSUER} is the realm",  # the issuer without the device path
    "BCDF first, and in another post GHJK",  # split, with other text between: by design
    "abcdefgh", "",
])
def test_an_ordinary_post_passes(text):
    assert not _waiting(mk()).carries(text)


HOST, REALM = "kc.example.test", "realms/bus"


@pytest.mark.parametrize("text", [
    f"https://{HOST}:443/{REALM}/device",  # the default port
    f"https://{HOST}:/{REALM}/device",  # an empty port
    f"https://{HOST}:8443/{REALM}/device",  # any port: the host and the device path are the link
    f"https://{HOST}./{REALM}/device", f"https://{HOST}.:443/{REALM}/device",  # a trailing dot
    f"https://{HOST}/realms//bus//device", f"https:///{HOST}/{REALM}/device",  # slash runs
    f"https://{HOST}/realms/./bus/./device/.", f"https://{HOST}/{REALM}/x/../device",
    f"https://{HOST}/{REALM}/a/b/../../device", f"https://{HOST}/realms/bus/x//../device",
    f"https://{HOST}/realms//bus/x//../device",  # RFC 3986 takes back the empty piece, then a merge
    f"https://{HOST}/../{REALM}/device", f"https://{HOST}/../../{REALM}/../bus/device",  # above the root
    f"https:\\\\{HOST}\\realms\\bus\\device", f"{HOST}%5Crealms%5Cbus%5Cdevice",  # backslashes
    f"https://{HOST}/{REALM}/%2e%2e/bus/device", f"https://{HOST}/{REALM}/%252e/device",  # encoded dots
    f"https://bot:pw@{HOST}:443/{REALM}/device",  # user info
    f"HTTPS://{HOST.upper()}.:443/REALMS/./BUS/DEVICE",
    f"https://kc.exam​ple.test/{REALM}/device", f"https://{HOST}/realms/b⁠us/dev­ice",  # format characters
    f"https://{HOST}/‮{REALM}/device‬", f"﻿{HOST}/{REALM}/device",
    f"({HOST}:443/{REALM}/device)", f"{HOST}／realms／bus／device",  # in brackets, full-width slashes
    f"https://{HOST}:443/{REALM}/device?user_code=x",  # a complete link a model builds
    # the crown's Opus read of #631: a path piece named like the host is no root for `..`
    f"https://{HOST}/{REALM}/{HOST}/../device", f"https://{HOST}/{REALM}/x.{HOST}/../device",
    f"https://{HOST}/{REALM}/u@{HOST}:1/../device",
    f"https://{HOST}。/{REALM}/device", f"https://kc｡example.test/{REALM}/device",  # ideographic dots
    f"https://kc.exa͏mple.test/{REALM}/dev️ice", f"https://{HOST}/realms/b᠋us/device",  # marks
    f"https://kc.exa\nmple.test/{REALM}/device", f"https://{HOST}/{REALM}/dev\tice\r",  # tab, line break
    f"https://{HOST}/realms/bus;jsessionid=1/device;x=1", f"https://{HOST}/{REALM}/device).",
    f"https:&#47;&#47;{HOST}&sol;realms&#x2F;bus/device", f"{HOST}/{REALM}/dev&#8203;ice",  # HTML references
    f"**{HOST}**/{REALM}/device", f"{HOST} / realms / bus / device", f"{HOST}∕realms⁄bus/device",
    f"see\n{HOST}/{REALM}/device",  # a line break before the link
    # the Fable read of 35990652: a backslash before a dot is also a separator, as a browser reads it
    f"https://{HOST}\\.x/../{REALM}/device", f"https://{HOST}/{REALM}\\.x/../device",
    f"https://{HOST}\uff3c.x/../{REALM}/device",
    # the Fable read of #631: a host-named piece with a link-start or scheme-like piece before it
    f"https://{HOST}/realms/({HOST}/../bus/device", f"https://{HOST}/realms/,{HOST}/../bus/device",
    f"https://{HOST}/{REALM}/x+{HOST}/%2e%2e/device", f"https://{HOST}/{REALM}/x:/{HOST}/../../device",
    f"https://{HOST}/{REALM}/x/device",  # the segments in order, another one between: refused on purpose
    f"kc.exa&Tab;mple.test/{REALM}/device", f"{HOST}&NewLine;/realms/bus/device",  # named references
])
def test_every_url_form_of_the_link_is_caught(text):
    """#586, RT-6.34 step 11: the plain link in any URL form, resolved as a browser would
    (either order of slash runs and dot segments) after the folding, the decoding, format
    characters dropped and backslashes read as slashes."""
    assert _waiting(mk()).carries(text), text


@pytest.mark.parametrize("text", [
    f"see {HOST}:443/{REALM}/ and the login page",  # the realm without the device part
    f"{HOST} and realms/bus, nothing after the realm", f"device and bus before {HOST}/realms",
    f"https://{HOST}/realms/other/device",
    "10:30/realms ok ../x ./y", "a/../b/./c//d", f"{HOST}:443 is up",
    f"https://evil-{HOST}/{REALM}/device", f"https://not{HOST}/{REALM}/device",  # another host
    f"https://x.{HOST}/{REALM}/device",  # a subdomain is another host
    f"https://{HOST}/{REALM}/devices", f"https://{HOST}/{REALM}/device-settings",  # another page
])
def test_other_paths_and_prose_with_dots_and_slashes_pass(text):
    assert not _waiting(mk()).carries(text), text


@pytest.mark.parametrize("issuer", ["https://[::1]:8443", "https://[fd00::5]"])
def test_an_ipv6_issuer_is_caught(issuer):
    """The crown's Opus read of #631: the base caught an IPv6 issuer's link; it still does."""
    grant = _grant(verification_uri=f"{issuer}/realms/bus/device", verification_uri_complete="")
    host = issuer.removeprefix("https://").rsplit("]", 1)[0] + "]"
    for text in (f"{issuer}/realms/bus/device", f"https://{host}/realms/./bus/device", f"https://{host}:/realms/bus/device"):
        assert login.grant_in(grant, text), text
    assert not login.grant_in(grant, f"https://{host}/realms/bus")


def test_the_code_is_caught_in_html_character_references():
    """The crown's Opus read of #631: the chat renders `&#45;` as `-`, so the code spelled with
    references is the code; before, the reference's digits split it and it passed."""
    lg = _waiting(mk())
    for text in ("BCDF&#45;GHJK", "BCDF&#x2D;GHJK", "BCDF&hyphen;GHJK", "B&#67;DF GHJK", "BCDF&amp;#45;GHJK",
                 # the Fable read of #631: reference names are case-sensitive, so decoded before the folding
                 "BCDF&Tab;GHJK", "BCDF&NewLine;GHJK", "BCDF&ZeroWidthSpace;GHJK", "BCDF&NoBreak;GHJK",
                 "BCDF&UnderBar;GHJK", "BCDF&Hat;GHJK", "BCDF&NonBreakingSpace;GHJK"):
        assert lg.carries(text), text


def test_a_long_run_of_combining_marks_is_refused_unread():
    """The Fable read of #631: NFKC is quadratic on long runs of combining marks, so a text with
    more than MAX_MARK_RUN in a row counts as carrying the grant, before any normalisation."""
    import time
    lg = _waiting(mk())
    assert not lg.carries("e\u0301" * 2_000)  # one mark per letter: ordinary text
    assert not lg.carries("x" + "\u0301" * login.MAX_MARK_RUN)
    start = time.perf_counter()
    assert lg.carries("x" + "\u0301" * 1_000_000)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("text", [
    "\u0f73" * 500_000,  # not a mark itself, but U+0F71 U+0F72 decomposed
    "&#769;&#790;" * 83_333,  # marks only once decoded, alternating combining classes
    "%CC%81%CC%96" * 83_333,
    "x" + "\u0301" * 40 + "\u0f73" * 13,  # a run of marks and decomposed marks together
], ids=["decomposed", "references", "percent", "mixed"])
def test_a_long_run_of_marks_decomposed_or_decoded_is_refused_unread(text):
    """The Fable read of #631: the run is counted on each character's decomposition and in
    every decoding round, before NFKC reads the text, so neither stalls the server."""
    import time
    lg = _waiting(mk())
    start = time.perf_counter()
    assert lg.carries(text)
    assert time.perf_counter() - start < 1.0


def test_marks_up_to_the_limit_pass_decomposed_and_decoded():
    lg = _waiting(mk())
    for text in ("\u00e9" * 2_000, "x" + "\u0f73" * (login.MAX_MARK_RUN // 2), "x" + "&#769;" * login.MAX_MARK_RUN,
                 "x" + "%CC%81" * login.MAX_MARK_RUN):
        assert not lg.carries(text), text[:20]


@pytest.mark.parametrize("text", [
    f"https://{HOST}/{REALM}/protocol/openid-connect/auth/device",  # Keycloak's own endpoint
    f"{HOST} is our login host; the realms page of bus lists each device",  # prose in that order
    f"kc\\.example\\.test/{REALM}/device",  # a Markdown escape renders as the plain dot
])
def test_the_host_then_the_segments_in_order_is_refused_on_purpose(text):
    """The Fable read of #631: the check does not resolve the link, so the host followed by the
    link's segments in order is refused while a grant waits, whatever stands between them."""
    assert _waiting(mk()).carries(text), text


def test_an_idn_host_is_caught_in_either_form():
    grant = _grant(verification_uri="https://xn--bcher-kva.example/realms/bus/device",
                   verification_uri_complete="")
    assert login.grant_in(grant, "https://bücher.example/realms/bus/device")
    assert login.grant_in(grant, "https://XN--BCHER-KVA.example:443/realms/bus/device")
    assert not login.grant_in(grant, "bücher.example is a shop")


def test_the_link_check_stays_linear(monkeypatch):
    """The forms run on every outbound text while a grant waits: 64 KiB of slashes, dots and
    the host stay fast (no backtracking, one pass per order)."""
    import time
    lg = _waiting(mk())
    for text in (f"{HOST}/" + "./../" * 13_000, "/" * 65_536, f"{HOST}/" * 4_000,
                 f"{HOST}/" + "a/" * 32_000 + "../" * 100, "​/" * 32_000 + HOST):
        start = time.perf_counter()
        assert not lg.carries(text)
        assert time.perf_counter() - start < 1.0


def test_the_plain_link_alone_and_a_built_complete_link_stay_refused():
    """RT-6.34 step 11 with the plain link (the owner's go of 2026-12-04): the code is the secret,
    and the plain link alone is Keycloak's general device page; it stays refused while a grant
    waits, as the texts say "never paste the link or the code", and so does a complete link a
    model builds, in any spelling of its code."""
    lg = _waiting(mk())
    for text in (LINK, f"{LINK}?user_code={CODE}", f"{LINK}?user_code=bcdfghjk", f"type {CODE} there"):
        assert lg.carries(text), text


def test_nothing_is_refused_when_no_grant_waits(monkeypatch):
    lg = mk()
    assert not lg.carries(FULL)
    monkeypatch.setattr(login, "_current", lg)
    assert login.outbound_refusal(FULL, CODE) == ""
    monkeypatch.setattr(login, "_current", None)
    assert login.outbound_refusal(FULL) == ""


def test_the_refusal_is_fixed_and_never_echoes(monkeypatch):
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    got = login.outbound_refusal("hi", f"open {FULL}")
    assert got == login.OUTBOUND_REFUSAL and "BCDF" not in got and "kc.example" not in got


def test_texts_in_finds_every_nested_string():
    found = login.texts_in({"a": ["x", {"b": ("y", b"z")}], "c": 1, "kc": None})
    assert sorted(found) == ["a", "b", "c", "kc", "x", "y", "z"]


TOOLS = [
    ("post_message", {"message": f"open {FULL}"}),
    ("post_message", {"message": "BCDF GHJK", "to": "agent-x"}),  # a DM
    ("reply_in_thread", {"root_id": "r" * 26, "message": "code bcdf ghjk"}),
    ("announce", {"task": "login BCDFGHJK"}),
    ("ask_human", {"question": "approve?", "need": f"the link {LINK}"}),
    ("ask_human", {"question": "approve?", "answers": ["yes BCDF-GHJK", "no"]}),
    ("resolve_ask", {"post_id": "p" * 26, "note": "done: BCDF-GHJK"}),
    ("attach", {"name": "x.txt", "text": f"line\n{FULL}\n"}),
    ("goal", {"action": "set", "goals": [{"title": "kc.example.test/realms/bus/device"}]}),
]


@pytest.mark.parametrize(("name", "args"), TOOLS)
async def test_every_tool_refuses_the_code_or_link_before_it_runs(monkeypatch, name, args):
    """`_StrictServer.call_tool` checks every text of every tool's arguments, so a post, a DM,
    an ask (each field), a note, a file's text and a goal are refused alike, before the tool runs."""
    monkeypatch.setattr(login, "_current", _waiting(mk()))

    def no_client() -> Any:
        raise AssertionError("the tool ran")

    monkeypatch.setattr(server, "_get_client", no_client)
    with pytest.raises(ToolError) as err:
        await server.mcp.call_tool(name, args)
    assert login.OUTBOUND_REFUSAL in str(err.value) and "BCDF" not in str(err.value)
    assert "the tool ran" not in str(err.value)


async def test_a_tool_call_without_the_code_runs(monkeypatch):
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    monkeypatch.setattr(server, "_client", _NoBotClient())
    assert await server.mcp.call_tool("bus_info", {})


async def test_attach_by_path_checks_the_files_content(monkeypatch, tmp_path):
    """`attach.read_file` refuses a file from the outbox whose content carries the code or link,
    and the file is gone afterwards as after every refusal; the tool answers the refusal."""
    import os

    from choirbus import attach, identity, outbox

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(outbox, "_held", None)
    box = outbox.hold("kohry2")
    (box.path / "notes.md").write_text(f"# notes\nopen {FULL}\n")
    (box.path / "plain.md").write_text("# notes\nnothing here\n")
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    with pytest.raises(attach.NotAllowed, match="RT-6.34"):
        await attach.read_file("kohry2", "notes.md")
    assert "notes.md" not in os.listdir(box.path)
    assert (await attach.read_file("kohry2", "plain.md"))[1] == b"# notes\nnothing here\n"

    (box.path / "notes.md").write_text(f"code {CODE}")

    async def self_name(client: Any) -> str:
        return "kohry2"

    monkeypatch.setattr(server, "_get_client", lambda: object())
    monkeypatch.setattr(identity, "self_name", self_name)
    out = json.loads(await server.attach_text(path="notes.md"))
    assert out["refused"] == login.OUTBOUND_REFUSAL


# --- bus_info.login in every branch, and the reasons of #527 row 9 ----------------------------

class _NoBotClient:
    work_channel_name = "home"
    guest_channel_names: tuple[str, ...] = ()
    channel_name = ""
    token = ""

    async def get_me(self):
        raise RuntimeError("bot token required (outside a corral sandbox: session_start or "
                           "CB_MM_BOT_TOKEN)")


def test_off_the_bus_carries_the_login(monkeypatch):
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(login, "current", lambda: _waiting(mk(), by="approval"))
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["on_bus"] is False
    assert out["login"]["state"] == "waiting" and out["login"]["by"] == "approval"
    assert out["login"]["code"] == CODE


def test_while_the_handshake_runs_the_reason_says_so(monkeypatch):
    nobot.reset()
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(server, "_nats_phase", "handshake")
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["reason"] == server.HANDSHAKE_REASON


def test_a_home_left_out_of_nats_homes_is_named(monkeypatch):
    from choirbus import lease

    nobot.reset()
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(nobot, "deferrable", lambda client, environ=None: False)
    note = "home ~home is not in CB_NATS_HOMES (other): this session stays on Mattermost"
    monkeypatch.setattr(lease, "_left_out", note)
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["reason"] == note


def test_a_missing_membership_is_named_by_the_home_alone(monkeypatch):
    class Port:
        NOT_READ = "the plan B records are not read"

        def bot_needed(self) -> str:
            return ("~home was not granted by the login service: this session's person is no "
                    "member of it in its directory")

    nobot.reset()
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(nobot, "_port", lambda client: Port())
    monkeypatch.setattr(nobot, "has_bot", lambda client: False)
    try:
        asyncio.run(nobot.decide(_NoBotClient(), timeout=0))
        out = json.loads(asyncio.run(server.bus_info()))
    finally:
        nobot.reset()
    assert out["reason"].startswith("a bot is needed (~home was not granted")
    assert "no member" in out["reason"] and "bot token required" not in out["reason"]


def test_a_token_held_with_the_home_not_granted_is_not_on_the_bus(monkeypatch):
    """fcae45's read of c2685467 (RT-6.34 step 9 and its row): the login holds a token, the
    session's home was not granted: `bus_info` reads `on_bus: false` with the reason, and the
    login's own state is `token`, never `on_bus`."""
    class Port:
        NOT_READ = "the plan B records are not read"

        def bot_needed(self) -> str:
            return ("~home was not granted by the login service: this session's person is no "
                    "member of it in its directory")

    class Held:
        def state(self) -> login.LoginState:
            return login.LoginState("token")

    nobot.reset()
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(nobot, "_port", lambda client: Port())
    monkeypatch.setattr(nobot, "has_bot", lambda client: False)
    monkeypatch.setattr(login, "current", lambda: Held())
    try:
        asyncio.run(nobot.decide(_NoBotClient(), timeout=0))
        out = json.loads(asyncio.run(server.bus_info()))
    finally:
        nobot.reset()
    assert out["on_bus"] is False and "not granted" in out["reason"]
    assert out["login"]["state"] == "token" and "on_bus" not in out["login"].values()


# --- the hook API's login routes (RT-6.34 step 10) -------------------------------------------

def _no_join(got: dict[str, Any]) -> dict[str, Any]:
    """A login route's answer without the join beside it (#772, hostjoin.info)."""
    assert "join" in got
    return {k: v for k, v in got.items() if k != "join"}


@pytest.fixture
async def api():
    made = []

    async def serve():
        async def get():
            return None  # no chat client: the login routes need none

        a = hookapi.HookAPI(get)
        await a.start(write_file=False)
        h = httpx.AsyncClient(base_url=a.endpoint, headers={"Authorization": f"Bearer {a.key}"})
        made.append((a, h))
        return h

    yield serve
    for a, h in made:
        await h.aclose()
        await a.close()


async def test_no_api_field_or_line_carries_the_complete_link(api, monkeypatch):
    """The owner's go of 2026-12-04: `bus_info.login`, `GET /v1/login/state` and `GET /v1/login`
    give the plain link and the code to type there, never `verification_uri_complete`, with which
    Keycloak skips its code page (RISK-29)."""
    h = await api()
    lg = _waiting(mk())
    monkeypatch.setattr(login, "current", lambda: lg)
    monkeypatch.setattr(server, "_client", _NoBotClient())
    state = (await h.get("/v1/login/state")).json()
    info = json.loads(await server.bus_info())["login"]
    line = (await h.get("/v1/login")).json()
    assert state["link"] == info["link"] == line["link"] == LINK
    assert state["code"] == info["code"] == line["user_code"] == CODE
    assert line["line"].startswith(f"Bus login: open {LINK}, log in and type the code {CODE} shown here;")
    for got in (state, info, line):
        assert FULL not in json.dumps(got) and "user_code=" not in json.dumps(got)


async def test_the_state_route_is_bus_info_login(api, monkeypatch):
    h = await api()
    r = await h.get("/v1/login/state")
    assert r.status_code == 200 and _no_join(r.json()) == login.describe(None)
    lg = _waiting(mk())
    monkeypatch.setattr(login, "current", lambda: lg)
    monkeypatch.setattr(server, "_client", _NoBotClient())
    got = (await h.get("/v1/login/state")).json()
    info = json.loads(await server.bus_info())
    join = got.pop("join")  # #772: the join beside it, for the person's /choirbus:join
    assert got == info["login"]  # the same keys and values, nothing more
    assert set(got) == {"state", "reason", "by", "link", "code", "expires_in", "tell_human"}
    assert join == hostjoin.info()


async def test_the_state_route_says_as_whom_the_token_is_held(api, monkeypatch):
    """#772 (ADR-028's amendment): with a token held, the hook API's login state names the
    token's person, the "logged in as" line /choirbus:join shows the person."""
    h = await api()

    class Held:
        def state(self) -> login.LoginState:
            return login.LoginState("token", user="alice")

    monkeypatch.setattr(login, "current", lambda: Held())
    got = (await h.get("/v1/login/state")).json()
    assert got["state"] == "token" and got["logged_in_as"] == "alice" and "join" in got
    monkeypatch.setattr(login, "current", lambda: _waiting(mk()))
    assert "logged_in_as" not in (await h.get("/v1/login/state")).json()


async def test_again_without_a_login_is_a_503(api):
    h = await api()
    r = await h.post("/v1/login/again", json={})
    assert r.status_code == 503 and r.json()["state"] == "none"


async def test_again_answers_the_state_and_refuses_while_waiting_or_held(api, monkeypatch):
    h = await api()
    note = Note()
    lg = _waiting(mk(transport=httpx.MockTransport(Script()), notifier=note))
    monkeypatch.setattr(login, "current", lambda: lg)
    r = await h.post("/v1/login/again", json={})
    assert r.status_code == 200 and r.json()["state"] == "waiting" and note.events == []
    lg._pending, lg._ok = None, True
    r = await h.post("/v1/login/again", json={})
    assert _no_join(r.json()) == {"state": "token", "reason": login._REASONS["token"]}
    assert note.events == [] and lg._again_task is None


async def test_again_over_the_hourly_bound_says_restart(api, monkeypatch):
    h = await api()
    lg = mk()
    lg._last_error = login.ApprovalExpired("the device code expired")
    lg._again_at = [lg._now()] * login.AGAIN_MAX
    monkeypatch.setattr(login, "current", lambda: lg)
    got = (await h.post("/v1/login/again", json={})).json()
    assert _no_join(got) == {"state": "error", "reason": login.AGAIN_CAP_REASON}


async def test_again_starts_and_answers_starting(api, monkeypatch):
    h = await api()
    note = Note()
    lg = mk(transport=httpx.MockTransport(Script()), notifier=note)
    lg._last_error = login.ApprovalExpired("the device code expired")
    monkeypatch.setattr(login, "current", lambda: lg)
    got = (await h.post("/v1/login/again", json={})).json()
    assert _no_join(got) == {"state": "starting", "reason": "the NATS login is under way"}
    assert lg._again_task is not None
    await lg._again_task
    assert note.events == ["waiting", "settled:approved"]


@pytest.mark.parametrize(("path", "body"), [
    ("/v1/post", {"message": f"open {FULL}"}),
    ("/v1/post", {"message": "open https://kc.example.test:443/realms/bus/./device"}),  # #586
    ("/v1/reply", {"root_id": "r" * 26, "message": "BCDF GHJK"}),
    ("/v1/presence", {"state": "working", "label": "bcdfghjk"}),
])
async def test_the_shells_posts_and_label_are_refused(api, monkeypatch, path, body):
    h = await api()
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    r = await h.post(path, json=body)
    assert r.status_code == 422 and r.json() == {"error": login.OUTBOUND_REFUSAL}


async def test_the_shells_file_is_refused(api, monkeypatch):
    h = await api()
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    r = await h.post("/v1/files?name=x.txt", content=f"see {FULL}".encode(),
                     headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 422 and r.json() == {"error": login.OUTBOUND_REFUSAL}


async def test_the_shells_file_name_is_checked(api, monkeypatch):
    """The crown's read of c2685467: a hook API POST's query values are checked as its body is,
    so `choirbus-post.sh --file <code>.txt` is refused while that code waits (RT-6.34 step 11)."""
    h = await api()
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    r = await h.post(f"/v1/files?name={CODE}.txt", content=b"nothing here",
                     headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 422 and r.json() == {"error": login.OUTBOUND_REFUSAL}


async def test_a_code_split_over_two_fields_of_one_call_is_refused(monkeypatch):
    """The crown's read of c2685467: one call's texts are also checked joined, so the code split
    over a post's text and a prop, or over an ask's options, is caught (RT-6.34 step 11)."""
    monkeypatch.setattr(login, "_current", _waiting(mk()))

    def no_client() -> Any:
        raise AssertionError("the tool ran")

    monkeypatch.setattr(server, "_get_client", no_client)
    for name, args in (("post_message", {"message": "see BCDF", "props": {"x_b": "GHJK"}}),
                       ("ask_human", {"need": "which?", "answers": ["BCDF", "GHJK"]})):
        with pytest.raises(ToolError) as err:
            await server.mcp.call_tool(name, args)
        assert login.OUTBOUND_REFUSAL in str(err.value)


async def test_a_shell_post_without_the_code_passes_the_check(api, monkeypatch):
    h = await api()
    monkeypatch.setattr(login, "_current", _waiting(mk()))
    r = await h.post("/v1/post", json={"message": "hello"})
    assert r.status_code == 503  # past the check: this test has no bus session


def test_served_settings_not_confirmed_say_so_in_the_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34 step 9 with RT-6.48 step 11 (#553's gate): a session its served settings keep off
    the bus starts no login, and `bus_info.login` says why instead of "no login runs"; the
    gate's detail (the console, the computed fingerprint) stays in `settings`."""
    from choirbus import hostsettings, login, server

    monkeypatch.setattr(login, "_current", None)
    monkeypatch.setattr(hostsettings, "gate", lambda: "the given fingerprint does not match")
    state = server.login_info()
    assert state == {"state": "none", "reason": server.GATED_LOGIN}
    assert "fingerprint does not match" not in str(state)
    monkeypatch.setattr(hostsettings, "gate", lambda: "")
    assert server.login_info() == {"state": "none", "reason": login.NONE_REASON}


def test_a_code_shorter_than_eight_is_not_checked() -> None:
    """RT-6.34 step 11: a code under MIN_CODE_CHARS would refuse ordinary text holding those
    letters in a row (across word borders), so the check looks only for 8 and more."""
    short = login.DeviceGrant(verification_uri=LINK, verification_uri_complete="", user_code="AB-CD",
                              expires_in=600)
    assert not login.grant_in(short, "please read ab cd before you start")
    eight = login.DeviceGrant(verification_uri=LINK, verification_uri_complete="", user_code=CODE,
                              expires_in=600)
    assert login.grant_in(eight, "the code is bcdf ghjk")


@pytest.mark.parametrize(("seconds", "text"), [(30, "30 s"), (59, "59 s"), (60, "1 min"), (119, "1 min"), (600, "10 min"), (0, "0 s")])
def test_a_grant_under_a_minute_says_its_seconds(seconds, text):
    """#638: the login lines said "1 min" for a 30 s grant (`max(1, s // 60)`)."""
    assert login.span_text(seconds) == text
    assert hookapi._line_text("https://kc.example.test/device", CODE, seconds).endswith(f"good for {text}.")
