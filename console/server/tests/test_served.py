"""The served settings, end to end (RT-6.48; ADR-015, the addition of
2026-12-03, points 1, 2 and 4): ``GET /settings/v1`` public beside the login,
one row per value of the ADR's table, what is never served, the rate bound of
its own, the pin as the start checked it, and the operator's fingerprint
command."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from choirbus import served as host_served

from console_server import auth, config, fingerprint, served, telemetry
from console_server.app import Console
from test_http import _read_answer, get

FIX = Path(__file__).parent / "fixtures" / "pin"
REAL_COMMIT = "83b334fb186535e9e71327c27615d1c1b0f6f9ff"


def raw_key() -> str:
    pub = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.urlsafe_b64encode(pub).rstrip(b"=").decode()


KEY1, KEY2 = raw_key(), raw_key()
# one good value per row of the ADR's table, by the console's setting
GOOD = {
    "CB_CONSOLE_SERVE_LOGIN_ISSUER": "https://id.example.org/realms/bus",
    "CB_CONSOLE_SERVE_LOGIN_CLIENT_ID": "choirbus",
    "CB_CONSOLE_SERVE_NATS_URL": "tls://nats.example.org:4222",
    "CB_CONSOLE_SERVE_RECORDS_URL": "https://bridge.example.org",
    "CB_CONSOLE_SERVE_RECORD_SIGNERS": f"{KEY1},{KEY2}",
    "CB_CONSOLE_SERVE_MM_CHAT_URL": "https://chat.example.org",
    "CB_CONSOLE_SERVE_MM_TEAM": "bus",
    "CB_CONSOLE_SERVE_MM_CHANNEL": "agents",
    "CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL": "ai-agent-bus-dev",
    "CB_CONSOLE_SERVE_NATS_HOMES": "ai-agent-bus-dev,chat-next",
    "CB_CONSOLE_SERVE_MM_BRIDGE_BOT": "bridge-bot",
}
BASE_ENV = {"CB_CONSOLE_PUBLIC_URL": "http://127.0.0.1:8747", "CB_CONSOLE_LOGIN_OFF": "1",
            "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222"}


def find(monkeypatch: pytest.MonkeyPatch, **env: str) -> config.Settings:
    for k, v in {**BASE_ENV, **env}.items():
        monkeypatch.setenv(k, v)
    return config.find()


async def started(settings: config.Settings) -> Console:
    c = Console(dataclasses.replace(settings, listen_port=0, nats_url=""))
    await c.start()
    return c


async def ask(c: Console, path: str, extra: str = "", method: str = "GET"
              ) -> tuple[int, dict[str, Any], bytes]:
    """A raw request with extra header lines (X-Forwarded-For, Origin)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", c._http.bound_port)  # type: ignore[union-attr]
    body = "Content-Length: 0\r\n" if method == "POST" else ""
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: x\r\n{body}{extra}\r\n".encode())
    answer = await asyncio.wait_for(_read_answer(reader), 5.0)
    writer.close()
    return answer


def no_cors(headers: dict[str, Any]) -> bool:
    return not any(k.startswith("access-control-") for k in headers)


# --- the settings ---------------------------------------------------------------

def test_the_serve_settings_are_the_adr_table_by_the_hosts_names() -> None:
    assert tuple(h for h, _c in config.SERVE) == host_served.SERVED
    assert all(c.startswith("CB_CONSOLE_SERVE_") for _h, c in config.SERVE)
    assert set(GOOD) == {c for _h, c in config.SERVE}


@pytest.mark.parametrize("host_name,name", config.SERVE)
async def test_each_row_is_served_when_set_and_absent_when_unset(
        monkeypatch: pytest.MonkeyPatch, host_name: str, name: str) -> None:
    alone = find(monkeypatch, **{name: GOOD[name]})
    assert alone.served == ((host_name, GOOD[name]),)
    c = await started(alone)
    try:
        status, headers, body = await get(c, "/settings/v1")
        assert status == 200
        assert json.loads(body)["settings"] == {host_name: GOOD[name]}
        monkeypatch.delenv(name)
        c2 = await started(config.find())
        try:
            _s, _h, body2 = await get(c2, "/settings/v1")
            assert host_name not in json.loads(body2)["settings"]
        finally:
            await c2.stop()
    finally:
        await c.stop()


async def test_all_served_in_the_tables_order_with_the_shape_and_headers(
        monkeypatch: pytest.MonkeyPatch) -> None:
    c = await started(find(monkeypatch, **GOOD))
    try:
        status, headers, body = await get(c, "/settings/v1")
        assert status == 200
        assert headers["content-type"] == "application/json"
        assert headers["cache-control"] == "no-store"
        assert no_cors(headers)
        data = json.loads(body)
        assert list(data) == ["form", "settings", "pin", "pin_status"]
        assert data["form"] == 1
        assert list(data["settings"]) == list(host_served.SERVED)
        assert (data["pin"], data["pin_status"]) == (None, "no pin")
        assert len(body) <= config.SERVED_BODY_MAX
        # what a host reads from it, and the fingerprint over it
        answer = host_served.parse_answer(body)
        assert answer.settings["MM_REGISTRAR_KEYS"] == f"{KEY1},{KEY2}"
        assert len(host_served.fingerprint(answer.settings)) == 64
    finally:
        await c.stop()


async def test_none_set_serves_an_empty_settings_object() -> None:
    c = await started(config.Settings(public_url="http://127.0.0.1:8747", login_off=True))
    try:
        status, _h, body = await get(c, "/settings/v1")
        assert status == 200
        assert json.loads(body) == {"form": 1, "settings": {}, "pin": None, "pin_status": "no pin"}
    finally:
        await c.stop()


@pytest.mark.parametrize("name,value", [
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "http://id.example.org/realms/bus"),
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "https://id.example.org/realms/bus?x=1"),
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "https://id.example.org/#f"),
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "https:///no-host"),
    ("CB_CONSOLE_SERVE_RECORDS_URL", "http://bridge.example.org"),
    ("CB_CONSOLE_SERVE_RECORDS_URL", "https://u:p" + "@bridge.example.org"),
    ("CB_CONSOLE_SERVE_MM_CHAT_URL", "http://chat.example.org"),
    ("CB_CONSOLE_SERVE_MM_CHAT_URL", "https://chat.example.org:99999"),
    ("CB_CONSOLE_SERVE_NATS_URL", "nats://nats.example.org:4222"),
    ("CB_CONSOLE_SERVE_NATS_URL", "tls://a.example.org,nats://b.example.org"),
    ("CB_CONSOLE_SERVE_NATS_URL", "tls://user:token" + "@nats.example.org"),
    ("CB_CONSOLE_SERVE_RECORD_SIGNERS", "not-a-key"),
    ("CB_CONSOLE_SERVE_RECORD_SIGNERS", f"{KEY1},broken"),
    ("CB_CONSOLE_SERVE_MM_TEAM", "bus\x1b[31m"),
    ("CB_CONSOLE_SERVE_MM_BRIDGE_BOT", "bo\x85t"),
    ("CB_CONSOLE_SERVE_LOGIN_CLIENT_ID", "x" * 4097),
    ("CB_CONSOLE_SERVE_MM_TEAM", "${CB_MM_TEAM}"),
    # what could hide or turn a value an operator reads (RT-6.48): blanks,
    # backslashes, format characters (a bidi mark, a zero-width space), and an
    # empty item in the NATS list
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "https://exa mple.org/a b"),
    ("CB_CONSOLE_SERVE_LOGIN_ISSUER", "https://good.example\\.evil.example"),
    ("CB_CONSOLE_SERVE_MM_CHAT_URL", "https://chat.\u202eelpmaxe.org"),
    ("CB_CONSOLE_SERVE_MM_TEAM", "bus\u200b"),
    ("CB_CONSOLE_SERVE_MM_CHANNEL", "age\u00a0nts"),
    ("CB_CONSOLE_SERVE_NATS_URL", ","),
    ("CB_CONSOLE_SERVE_NATS_URL", "tls://a.example.org,"),
    ("CB_CONSOLE_SERVE_NATS_URL", "tls://a.example.org tls://b.example.org"),
    ("CB_CONSOLE_TRUSTED_PROXIES", "10.0.0.1,proxy.example.org"),
    ("CB_CONSOLE_PIN_TAG", "v0.110.0"),                      # without its commit
    ("CB_CONSOLE_PIN_COMMIT", REAL_COMMIT),                  # without its tag
    ("CB_CONSOLE_PIN_TAG_FILE", str(FIX / "v0.109.0.tag")),  # without a pin
])
def test_a_bad_value_stops_the_start(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    with pytest.raises(config.ConfigError) as err:
        find(monkeypatch, **{name: value})
    assert value not in str(err.value) or name == "CB_CONSOLE_TRUSTED_PROXIES"


@pytest.mark.parametrize("tag,commit", [("0.110.0", REAL_COMMIT), ("v0.110", REAL_COMMIT),
                                        ("v0.110.0", REAL_COMMIT[:39]), ("v0.110.0", "g" * 40)])
def test_a_pin_in_the_wrong_form_stops_the_start(monkeypatch: pytest.MonkeyPatch, tag: str,
                                                 commit: str) -> None:
    with pytest.raises(config.ConfigError):
        find(monkeypatch, CB_CONSOLE_PIN_TAG=tag, CB_CONSOLE_PIN_COMMIT=commit)


def test_a_too_large_answer_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    many = {n: "x" * 2000 for n in ("CB_CONSOLE_SERVE_MM_TEAM", "CB_CONSOLE_SERVE_MM_CHANNEL",
                                    "CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL", "CB_CONSOLE_SERVE_NATS_HOMES",
                                    "CB_CONSOLE_SERVE_MM_BRIDGE_BOT", "CB_CONSOLE_SERVE_LOGIN_CLIENT_ID",
                                    "CB_CONSOLE_SERVE_MM_TEAM")}
    many.update({n: "y" * 4000 for n in ("CB_CONSOLE_SERVE_MM_TEAM", "CB_CONSOLE_SERVE_MM_CHANNEL",
                                         "CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL",
                                         "CB_CONSOLE_SERVE_NATS_HOMES")})
    with pytest.raises(config.ConfigError, match="exceed"):
        find(monkeypatch, **many)


def test_trusted_proxies_read_as_the_bridge_reads_them(monkeypatch: pytest.MonkeyPatch) -> None:
    s = find(monkeypatch, CB_CONSOLE_TRUSTED_PROXIES=" 10.0.0.1, 192.168.1.7/24 ,,2001:db8::1 ")
    assert s.trusted_proxies == ("10.0.0.1/32", "192.168.1.0/24", "2001:db8::1/128")


def test_the_consoles_own_login_and_nats_settings_are_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    s = find(monkeypatch, CB_CONSOLE_ISSUER="https://kc.example.org/realms/ops",
             CB_CONSOLE_CLIENT_ID="console", CB_CONSOLE_NATS_URL="tls://nats.example.org:4222")
    assert s.served == ()


# --- public beside the login --------------------------------------------------------

async def test_public_while_the_login_is_on() -> None:
    settings = config.Settings(public_url="http://127.0.0.1:8747", issuer="http://127.0.0.1:8747/kc",
                               client_id="console", operator_group="operators", nats_url="",
                               served=(("CB_MM_TEAM", "bus"),))
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer, authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token", jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        status, _h, body = await get(c, "/settings/v1")
        assert status == 200 and json.loads(body)["settings"] == {"CB_MM_TEAM": "bus"}
        for path in ("/v1/me", "/v1/asks", "/v1/stats", "/metrics"):
            assert (await get(c, path))[0] == 401, path
        assert (await get(c, "/"))[0] == 303
        assert (await get(c, "/settings/v1", method="POST"))[0] == 405
        assert (await get(c, "/settings/v1?x=1"))[0] == 200
    finally:
        await c.stop()


async def test_no_cors_header_also_for_a_cross_site_origin() -> None:
    c = await started(config.Settings(public_url="http://127.0.0.1:8747", login_off=True))
    try:
        for extra in ("", "Origin: https://evil.example\r\n",
                      "Origin: https://evil.example\r\nAccess-Control-Request-Method: GET\r\n"):
            status, headers, _b = await ask(c, "/settings/v1", extra)
            assert status == 200 and no_cors(headers), extra
    finally:
        await c.stop()


async def test_never_served_on_any_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The fingerprint, the CA file and the trust list reach no answer."""
    ca = tmp_path / "ca.pem"
    ca.write_text("CA-FILE-MARKER-7f3a")
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "trust-list-marker-9c2e")
    monkeypatch.setenv("CB_NATS_CA_FILE", str(ca))
    s = dataclasses.replace(find(monkeypatch, **GOOD), nats_ca_file=str(ca))
    print_ = host_served.fingerprint(dict(s.served))
    c = await started(s)
    try:
        paths = [r for r in telemetry._ROUTES if r.startswith("/")] + [
            "/healthz", "/settings/v1", "/v1/threads/x", "/settings", "/settings/v1/fingerprint",
            "/settings/v2", "/fingerprint", "/.well-known/x"]
        for path in paths:
            for method in ("GET", "POST"):
                status, headers, body = await ask(c, path, method=method)
                seen = body + json.dumps(headers).encode()
                for secret in (print_.encode(), print_.upper().encode(), b"CA-FILE-MARKER",
                               str(ca).encode(), b"trust-list-marker", b"CB_TRUSTED_HUMANS",
                               b"CB_NATS_CA_FILE"):
                    assert secret not in seen, (path, method, secret)
    finally:
        await c.stop()


# --- the rate bound ---------------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def bound(*proxies: str) -> tuple[served.Bound, Clock]:
    clock = Clock()
    b = served.Bound.of(config.proxies(",".join(proxies)))
    b.now = clock
    return b, clock


def test_without_a_trusted_proxy_the_global_bucket_alone() -> None:
    b, clock = bound()
    for n in range(300):
        assert b.admit("192.0.2.7", f"198.51.100.{n % 250}") == 0.0, n
    wait = b.admit("192.0.2.8", "203.0.113.1")
    assert wait > 0 and served.retry_after(wait) == "1"
    clock.t += 0.2                                       # 5 a second come back
    assert b.admit("192.0.2.9", "") == 0.0
    assert b._clients == {}                              # no per-client bucket at all


def test_a_forged_forwarded_for_from_an_untrusted_peer_buys_no_fresh_bucket() -> None:
    b, _clock = bound("10.0.0.1")
    b.global_per_min = 50
    for n in range(50):
        assert b.admit("192.0.2.7", f"198.51.100.{n}") == 0.0
    assert b.admit("192.0.2.7", "198.51.100.250") > 0
    assert served.client_of("192.0.2.7", "198.51.100.1", b.proxies) is None
    assert b._clients == {}


def test_behind_a_trusted_proxy_each_client_has_twenty_a_minute() -> None:
    b, clock = bound("10.0.0.1")
    for _ in range(20):
        assert b.admit("10.0.0.1", "198.51.100.1") == 0.0
    wait = b.admit("10.0.0.1", "198.51.100.1")
    assert 2.9 < wait <= 3.0 and served.retry_after(wait) == "3"
    assert b.admit("10.0.0.1", "198.51.100.2") == 0.0  # another client still passes
    clock.t += 3.0
    assert b.admit("10.0.0.1", "198.51.100.1") == 0.0


def test_entries_a_client_wrote_left_of_the_proxys_own_do_not_count() -> None:
    b, _clock = bound("10.0.0.1")
    for n in range(20):
        assert b.admit("10.0.0.1", f"203.0.113.{n}, 198.51.100.1") == 0.0
    assert b.admit("10.0.0.1", "203.0.113.99, 198.51.100.1") > 0


def test_the_client_is_found_as_the_bridge_finds_it() -> None:
    p = served.Bound.of(config.proxies("10.0.0.1,10.1.0.0/16,2001:db8::/32")).proxies
    assert served.client_of("10.0.0.1", "", p) == "10.0.0.1"                  # no header: the proxy
    assert served.client_of("10.0.0.1", "198.51.100.1", p) == "198.51.100.1"
    assert served.client_of("10.0.0.1", "198.51.100.1, 10.1.2.3", p) == "198.51.100.1"  # past proxies
    assert served.client_of("10.0.0.1", "10.1.2.3, 10.1.2.4", p) == "10.0.0.1"  # only proxies
    assert served.client_of("10.0.0.1", "198.51.100.1, junk", p) == "10.0.0.1"  # no IP: the proxy
    assert served.client_of("10.0.0.1", "198.51.100.1,", p) == "10.0.0.1"      # empty entry
    assert served.client_of("::ffff:10.0.0.1", "198.51.100.1", p) == "198.51.100.1"
    assert served.client_of("2001:db8::5", "2001:db9::1", p) == "2001:db9::1"
    assert served.client_of("192.0.2.1", "198.51.100.1", p) is None
    assert served.client_of("", "198.51.100.1", p) is None


def test_the_global_300_holds_when_every_request_names_a_new_client() -> None:
    b, _clock = bound("10.0.0.1")
    admitted = sum(b.admit("10.0.0.1", f"2001:db8::{n:x}") == 0.0 for n in range(400))
    assert admitted == 300


def test_many_clients_keep_the_bucket_table_bounded() -> None:
    b, clock = bound("10.0.0.1")
    b.global_per_min = 10 ** 9
    for n in range(served.CLIENTS_MAX + 50):
        clock.t += 0.001
        b.admit("10.0.0.1", f"2001:db8::{n:x}")
    assert len(b._clients) <= served.CLIENTS_MAX


async def test_over_the_bound_a_429_with_retry_after_over_http() -> None:
    c = await started(config.Settings(public_url="http://127.0.0.1:8747", login_off=True,
                                      trusted_proxies=("127.0.0.1/32",)))
    try:
        c.bound.client_per_min = 2
        xff = "X-Forwarded-For: 203.0.113.9\r\nX-Forwarded-For: 198.51.100.4\r\n"
        assert (await ask(c, "/settings/v1", xff))[0] == 200
        assert (await ask(c, "/settings/v1", xff))[0] == 200
        status, headers, body = await ask(c, "/settings/v1", xff)
        assert status == 429 and headers["retry-after"] == "30"
        assert headers["cache-control"] == "no-store" and no_cors(headers)
        assert json.loads(body) == {"error": "too many requests"}
        # both lines counted as one list: the right-most is the proxy's word
        assert set(c.bound._clients) == {"198.51.100.4"}
        assert (await ask(c, "/settings/v1", "X-Forwarded-For: 198.51.100.5\r\n"))[0] == 200
        # the login's own budget is untouched (RISK-24)
        assert c._state_rate == type(c._state_rate)()
    finally:
        await c.stop()


# --- the pin, end to end ----------------------------------------------------------------

def pinned(tag: str = "v0.109.0", commit: str = REAL_COMMIT, tag_file: str = "v0.109.0.tag",
           signers: str = "release-owner.pub") -> config.Settings:
    return config.Settings(public_url="http://127.0.0.1:8747", login_off=True,
                           pin_tag=tag, pin_commit=commit,
                           pin_tag_file=str(FIX / tag_file) if tag_file else "",
                           release_signers_file=str(FIX / signers) if signers else "")


@pytest.mark.parametrize("settings,status", [
    (pinned(), None),
    (pinned(tag_file=""), "unsigned"),
    (pinned(signers=""), "unknown signer"),
    (pinned(signers="k1.pub"), "unknown signer"),
    (pinned(tag="v0.110.0"), "tag mismatch"),
    (pinned(commit="0" * 40), "commit mismatch"),
    (pinned(tag="v1.2.3", tag_file="namespace-file-v1.2.3.tag", signers="k1.pub"), "bad signature"),
    (config.Settings(public_url="http://127.0.0.1:8747", login_off=True), "no pin"),
])
async def test_the_pin_as_served_and_in_the_health_answer(settings: config.Settings,
                                                          status: str | None) -> None:
    c = await started(settings)
    try:
        _s, _h, body = await get(c, "/settings/v1")
        data = json.loads(body)
        health = (await get(c, "/healthz"))[2].decode()
        if status is None:
            assert data["pin"] == {"tag": "v0.109.0", "commit": REAL_COMMIT}
            assert "pin_status" not in data
            assert health == "ok\npin: verified\nmarketplace: off"
        else:
            assert data["pin"] is None and data["pin_status"] == status
            assert health == ("ok\npin: no pin\nmarketplace: off" if status == "no pin"
                              else f"ok\npin: not verified: {status}\nmarketplace: off")
        assert status is None or str(FIX) not in body.decode()
    finally:
        await c.stop()


# --- the operator's command -------------------------------------------------------------

def transport_of(body: bytes, status: int = 200, headers: dict[str, str] | None = None
                 ) -> httpx.MockTransport:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, content=body, headers=headers or {})
    t = httpx.MockTransport(handle)
    t.seen = seen  # type: ignore[attr-defined]
    return t


def console_body(monkeypatch: pytest.MonkeyPatch) -> bytes:
    s = find(monkeypatch, **GOOD)
    from console_server.pin import Pin
    return served.body(s, Pin("verified", "v0.110.0", "a" * 40))


def test_the_command_prints_the_six_values_the_fingerprint_and_what_they_prove(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    body = console_body(monkeypatch)
    t = transport_of(body)
    assert fingerprint.main(["https://console.example.org/"], transport=t, environ={}) == 0
    out = capsys.readouterr().out
    assert t.seen == ["https://console.example.org/settings/v1"]  # type: ignore[attr-defined]
    want = host_served.fingerprint(json.loads(body)["settings"])
    assert f"fingerprint: {want}" in out
    # ADR-028 point 2: the record hosts read it from, for the host name without port or path
    assert f'TXT record:  _choirbus.console.example.org. TXT "v=cb1 fp={want}"' in out
    for host_name in host_served.FINGERPRINTED:
        assert f"  {host_name}=" in out
    assert "CB_MM_TEAM" not in out
    assert "fetched from the console and prove nothing alone" in out
    assert "Compare each of the six with the services' own configuration" in out
    assert "by another way than the console" in out
    assert "pin: v0.110.0" in out


def test_the_command_names_no_record_for_an_ip_literal() -> None:
    """ADR-028 point 2: an IP literal has no name for a TXT record; its hosts need the
    fingerprint by hand."""
    answer = fingerprint.served.Answer({}, "", "", "no pin")
    out = fingerprint.report("https://[2001:db8::1]:8443/settings/v1", answer)
    assert ("TXT record:  none, the console's host has no name for one (an IP literal): hand the "
            "fingerprint out") in out


def test_the_commands_help_says_the_same(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        fingerprint.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "fetched from the console and prove nothing alone" in out
    assert "services' own configuration (Keycloak's realm and client, the NATS server" in out
    assert "by another way than the console" in out


@pytest.mark.parametrize("url,status,headers,body", [
    ("http://console.example.org", 200, None, b"{}"),
    ("https://console.example.org", 302, {"Location": "https://elsewhere.example/"}, b""),
    ("https://console.example.org", 200, None, b"x" * (host_served.ANSWER_MAX + 1)),
    ("https://console.example.org", 200, None,
     json.dumps({"form": 1, "settings": {"CB_LOGIN_CLIENT_ID": "a\nb"}, "pin": None,
                 "pin_status": "no pin"}).encode()),
    ("https://console.example.org", 200, None, b'{"form": 2}'),
])
def test_the_command_refuses(url: str, status: int, headers: dict[str, str] | None, body: bytes,
                             capsys: pytest.CaptureFixture[str]) -> None:
    assert fingerprint.main([url], transport=transport_of(body, status, headers), environ={}) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "console-settings-fingerprint:" in captured.err


def test_the_command_prints_a_value_escaped_so_no_mark_turns_it() -> None:
    """RT-6.48 step 7: a console cannot show the operator an address other
    than the one it serves: a bidi mark, a zero-width or other format
    character and a blank other than the space print as \\uXXXX, a backslash
    doubled."""
    assert fingerprint.shown("https://chat.‮elpmaxe.org") == "https://chat.\\u202eelpmaxe.org"
    assert fingerprint.shown("bus​") == "bus\\u200b"
    assert fingerprint.shown("a b") == "a\\u00a0b"
    assert fingerprint.shown("a\\b") == "a\\\\b"
    assert fingerprint.shown("https://büs.example.org/x y") == "https://büs.example.org/x y"
    answer = fingerprint.served.Answer({"CB_MM_CHAT_URL": "https://chat.‮elpmaxe.org"}, "", "", "no pin")
    out = fingerprint.report("https://console.example.org", answer)
    assert "‮" not in out and "CB_MM_CHAT_URL=https://chat.\\u202eelpmaxe.org" in out


# --- #671: CB_CONSOLE_SERVE_RECORD_SIGNERS, the old name refused since 0.114.0 -----------

def test_the_old_keys_name_alone_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """#671: the grace release is over; set alone (also empty) it refuses, naming no value."""
    for given in (f"{KEY1},{KEY2}", ""):
        with pytest.raises(config.ConfigError) as exc:
            find(monkeypatch, CB_CONSOLE_SERVE_REGISTRAR_KEYS=given)
        assert str(exc.value) == ("CB_CONSOLE_SERVE_REGISTRAR_KEYS is no longer read since 0.114.0;"
                                  " set CB_CONSOLE_SERVE_RECORD_SIGNERS instead")


def test_the_keys_under_both_console_names_differing_stop_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(config.ConfigError) as exc:
        find(monkeypatch, CB_CONSOLE_SERVE_RECORD_SIGNERS=KEY1, CB_CONSOLE_SERVE_REGISTRAR_KEYS=KEY2)
    assert "CB_CONSOLE_SERVE_RECORD_SIGNERS and CB_CONSOLE_SERVE_REGISTRAR_KEYS are both set" in str(exc.value)
    assert KEY1 not in str(exc.value) and KEY2 not in str(exc.value)


def test_the_keys_under_both_console_names_equal_are_served_once(monkeypatch: pytest.MonkeyPatch,
                                                                 caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(config, "_WARNED", set())
    settings = find(monkeypatch, CB_CONSOLE_SERVE_RECORD_SIGNERS=KEY1, CB_CONSOLE_SERVE_REGISTRAR_KEYS=KEY1)
    assert dict(settings.served) == {"MM_REGISTRAR_KEYS": KEY1}
    assert ("console: CB_CONSOLE_SERVE_REGISTRAR_KEYS is no longer read since 0.114.0 and can go:"
            " CB_CONSOLE_SERVE_RECORD_SIGNERS holds the same value") in caplog.text
    assert KEY1 not in caplog.text
